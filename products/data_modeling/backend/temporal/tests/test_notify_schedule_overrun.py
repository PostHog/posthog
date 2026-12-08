from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import unittest.mock

from temporalio.testing import ActivityEnvironment

from posthog.models import Organization, Team, User
from posthog.sync import database_sync_to_async

from products.data_modeling.backend.facade.contracts import ScheduleOverrun
from products.data_modeling.backend.facade.models import DAG, DataWarehouseSavedQuery, Node, NodeType
from products.data_modeling.backend.logic.node_frequency import node_states_by_saved_query, set_declared_target
from products.data_modeling.backend.temporal.activities import (
    RecordScheduleOverrunInputs,
    record_schedule_overrun_activity,
)
from products.data_modeling.backend.temporal.activities.notify_schedule_overrun import overrun_title
from products.notifications.backend.facade.api import TargetType

ACTIVITY_MODULE = "products.data_modeling.backend.temporal.activities.notify_schedule_overrun"
ACCESS_MODULE = "products.data_modeling.backend.temporal.activities.notify_materialization_failure"


async def _view_node(
    ateam: Team, adag: DAG, auser: User, name: str, target: timedelta | None = timedelta(minutes=15)
) -> Node:
    saved_query = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
        team=ateam, name=name, query={"query": "SELECT 1", "kind": "HogQLQuery"}, created_by=auser
    )
    node = await database_sync_to_async(Node.objects.create)(
        team=ateam, saved_query=saved_query, dag=adag, name=name, type=NodeType.MAT_VIEW
    )
    await database_sync_to_async(set_declared_target)(node, target)
    return node


def _inputs(
    ateam: Team,
    adag: DAG,
    nodes: list[Node],
    slowest: Node | None,
    *,
    run_started_at: str,
    tier_schedule: str = "900",
) -> RecordScheduleOverrunInputs:
    return RecordScheduleOverrunInputs(
        team_id=ateam.pk,
        dag_id=str(adag.id),
        interval_seconds=900,
        tier_schedule=tier_schedule,
        duration_seconds=41 * 60,
        run_started_at=run_started_at,
        node_ids=[str(node.id) for node in nodes],
        slowest_node_id=str(slowest.id) if slowest is not None else None,
    )


def _access_allowing(views_by_user: dict[int, set[str]]) -> type:
    class FakeAccess:
        def __init__(self, user: User, team: Team) -> None:
            self._views = views_by_user.get(user.id, set())

        is_organization_admin = False

        def check_access_level_for_object(self, obj: DataWarehouseSavedQuery, required_level: str) -> bool:
            return obj.name in self._views

    return FakeAccess


@pytest.mark.parametrize(
    "interval,duration,expected",
    [
        pytest.param(
            timedelta(minutes=15),
            timedelta(minutes=15, seconds=10),
            "Models set to refresh every 15 minutes took 16 minutes to run",
            id="just_over_the_interval",
        ),
        pytest.param(
            timedelta(hours=12),
            timedelta(hours=13, minutes=5),
            "Models set to refresh every 12 hours took 14 hours to run",
            id="hours_long",
        ),
    ],
)
def test_the_title_never_shows_a_run_as_short_as_its_interval(
    interval: timedelta, duration: timedelta, expected: str
) -> None:
    assert overrun_title(ScheduleOverrun(interval=interval, duration=duration, at=datetime.now(UTC))) == expected


@pytest.mark.asyncio
@pytest.mark.django_db
class TestRecordScheduleOverrun:
    async def test_marks_every_node_of_the_run_and_names_the_slowest_view(
        self, activity_environment: ActivityEnvironment, ateam: Team, adag: DAG, auser: User
    ) -> None:
        slow = await _view_node(ateam, adag, auser, "slow_orders")
        quick = await _view_node(ateam, adag, auser, "quick_orders")
        started_at = datetime.now(UTC) - timedelta(minutes=41)

        with unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create:
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, [slow, quick], slow, run_started_at=started_at.isoformat()),
            )

        saved_query_ids = [node.saved_query_id for node in (slow, quick) if node.saved_query_id]
        states = await database_sync_to_async(node_states_by_saved_query)(ateam.pk, saved_query_ids)
        assert len(states) == 2
        for state in states.values():
            assert state.schedule_overrun is not None
            assert (state.schedule_overrun.interval, state.schedule_overrun.duration) == (
                timedelta(minutes=15),
                timedelta(minutes=41),
            )
        data = mock_create.call_args.args[0]
        assert data.title == "Models set to refresh every 15 minutes took 41 minutes to run"
        assert "slow_orders took the longest" in data.body
        assert data.source_url == f"/project/{ateam.pk}/models/{slow.id}"

    async def test_one_notification_a_day_per_schedule(
        self, activity_environment: ActivityEnvironment, ateam: Team, adag: DAG, auser: User
    ) -> None:
        node = await _view_node(ateam, adag, auser, "orders")

        with unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create:
            for run_started_at, tier_schedule in (
                ("2026-08-12T10:00:00+00:00", "900"),
                ("2026-08-12T10:45:00+00:00", "900"),
                ("2026-08-13T10:00:00+00:00", "900"),
                ("2026-08-12T10:05:00+00:00", "900:5"),
            ):
                await activity_environment.run(
                    record_schedule_overrun_activity,
                    _inputs(ateam, adag, [node], node, run_started_at=run_started_at, tier_schedule=tier_schedule),
                )

        first, same_day, next_day, other_anchor = (call.args[0].idempotency_key for call in mock_create.call_args_list)
        assert first == same_day
        assert first != next_day
        assert first != other_anchor

    async def test_a_member_who_cannot_open_the_slowest_view_is_not_told(
        self,
        activity_environment: ActivityEnvironment,
        ateam: Team,
        adag: DAG,
        auser: User,
        aorganization: Organization,
    ) -> None:
        allowed = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"allowed-{uuid4()}@posthog.com", None
        )
        denied = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"denied-{uuid4()}@posthog.com", None
        )
        node = await _view_node(ateam, adag, auser, "salaries")

        with (
            unittest.mock.patch(f"{ACCESS_MODULE}.UserAccessControl", _access_allowing({allowed.id: {"salaries"}})),
            unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create,
        ):
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, [node], node, run_started_at=datetime.now(UTC).isoformat()),
            )
            data = mock_create.call_args.args[0]
            recipients = await database_sync_to_async(data.resolver.resolve)(TargetType.TEAM, str(ateam.pk), ateam.pk)

        assert allowed.id in recipients
        assert denied.id not in recipients

    async def test_a_view_linked_from_another_project_is_never_named(
        self,
        activity_environment: ActivityEnvironment,
        ateam: Team,
        adag: DAG,
        auser: User,
        aorganization: Organization,
    ) -> None:
        other_team = await database_sync_to_async(Team.objects.create)(organization=aorganization)
        foreign_query = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
            team=other_team, name="other_project_salaries", query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        node = await _view_node(ateam, adag, auser, "orders")
        node.saved_query = foreign_query
        await database_sync_to_async(node.save)()

        with unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create:
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, [node], node, run_started_at=datetime.now(UTC).isoformat()),
            )

        assert "other_project_salaries" not in mock_create.call_args.args[0].body

    async def test_a_failure_is_raised_so_temporal_retries_it(
        self, activity_environment: ActivityEnvironment, ateam: Team, adag: DAG, auser: User
    ) -> None:
        node = await _view_node(ateam, adag, auser, "orders")

        with (
            unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification", side_effect=RuntimeError("database gone")),
            pytest.raises(RuntimeError),
        ):
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, [node], node, run_started_at=datetime.now(UTC).isoformat()),
            )

    async def test_an_unnamed_notice_only_reaches_members_who_can_open_a_marked_view(
        self,
        activity_environment: ActivityEnvironment,
        ateam: Team,
        adag: DAG,
        auser: User,
        aorganization: Organization,
    ) -> None:
        stayed_reader = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"stayed-{uuid4()}@posthog.com", None
        )
        moved_reader = await database_sync_to_async(User.objects.create_and_join)(
            aorganization, f"moved-{uuid4()}@posthog.com", None
        )
        moved = await _view_node(ateam, adag, auser, "moved_orders", target=timedelta(hours=1))
        stayed = await _view_node(ateam, adag, auser, "stayed_orders")

        with (
            unittest.mock.patch(
                f"{ACCESS_MODULE}.UserAccessControl",
                _access_allowing({stayed_reader.id: {"stayed_orders"}, moved_reader.id: {"moved_orders"}}),
            ),
            unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create,
        ):
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, [moved, stayed], moved, run_started_at=datetime.now(UTC).isoformat()),
            )
            data = mock_create.call_args.args[0]
            recipients = await database_sync_to_async(data.resolver.resolve)(TargetType.TEAM, str(ateam.pk), ateam.pk)

        assert stayed_reader.id in recipients
        assert moved_reader.id not in recipients

    async def test_an_overrun_without_a_named_model_still_checks_warehouse_access(
        self, activity_environment: ActivityEnvironment, ateam: Team, adag: DAG, auser: User
    ) -> None:
        node = await _view_node(ateam, adag, auser, "orders")

        with unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create:
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, [node], None, run_started_at=datetime.now(UTC).isoformat()),
            )

        assert mock_create.call_args.args[0].resource_type == "warehouse_objects"

    @pytest.mark.parametrize(
        "moved_target,with_a_model_still_on_the_schedule",
        [
            pytest.param(timedelta(hours=1), True, id="moved_to_hourly"),
            pytest.param(None, False, id="turned_off"),
        ],
    )
    async def test_a_model_moved_off_the_schedule_during_the_run_is_left_out(
        self,
        activity_environment: ActivityEnvironment,
        ateam: Team,
        adag: DAG,
        auser: User,
        moved_target: timedelta | None,
        with_a_model_still_on_the_schedule: bool,
    ) -> None:
        moved = await _view_node(ateam, adag, auser, "moved_orders", target=moved_target)
        nodes = [moved]
        if with_a_model_still_on_the_schedule:
            nodes.append(await _view_node(ateam, adag, auser, "stayed_orders"))

        with unittest.mock.patch(f"{ACTIVITY_MODULE}.create_notification") as mock_create:
            await activity_environment.run(
                record_schedule_overrun_activity,
                _inputs(ateam, adag, nodes, moved, run_started_at=datetime.now(UTC).isoformat()),
            )

        saved_query_ids = [node.saved_query_id for node in nodes if node.saved_query_id]
        states = await database_sync_to_async(node_states_by_saved_query)(ateam.pk, saved_query_ids)
        marked = {node.name for node in nodes if states[str(node.saved_query_id)].schedule_overrun is not None}
        assert marked == ({"stayed_orders"} if with_a_model_still_on_the_schedule else set())
        if with_a_model_still_on_the_schedule:
            assert "moved_orders" not in mock_create.call_args.args[0].body
        else:
            mock_create.assert_not_called()
