from __future__ import annotations

from datetime import timedelta

import pytest
from unittest.mock import AsyncMock, patch

from django.conf import settings

from temporalio.client import ScheduleActionStartWorkflow

from posthog.temporal.ingestion_acceptance_test import schedule as schedule_module
from posthog.temporal.ingestion_acceptance_test.schedule import (
    SCHEDULE_ID,
    WORKFLOW_NAME,
    _build_schedule,
    _lane_schedule_id,
    create_ingestion_acceptance_test_schedule,
)
from posthog.temporal.ingestion_acceptance_test.types import IngestionAcceptanceTestInput


def _action(inputs: IngestionAcceptanceTestInput) -> ScheduleActionStartWorkflow:
    action = _build_schedule(inputs).action
    assert isinstance(action, ScheduleActionStartWorkflow)
    return action


class TestBuildSchedule:
    def test_targets_general_purpose_queue(self) -> None:
        assert _action(IngestionAcceptanceTestInput()).task_queue == settings.GENERAL_PURPOSE_TASK_QUEUE

    def test_starts_ingestion_acceptance_workflow(self) -> None:
        assert _action(IngestionAcceptanceTestInput()).workflow == WORKFLOW_NAME

    def test_passes_lane_to_workflow(self) -> None:
        action = _action(IngestionAcceptanceTestInput(lane="team2"))
        assert list(action.args) == [IngestionAcceptanceTestInput(lane="team2")]

    def test_interval_is_15_minutes(self) -> None:
        schedule = _build_schedule(IngestionAcceptanceTestInput())
        assert schedule.spec.intervals[0].every == timedelta(minutes=15)


class TestLaneScheduleId:
    def test_lane_schedule_id_format(self) -> None:
        assert _lane_schedule_id("team2") == "ingestion-acceptance-test-team2-schedule"


class TestDeployRegistry:
    def test_schedule_is_wired_into_deploy_registry(self) -> None:
        # Without this entry the schedule is never upserted on deploy and the
        # workflow never fires. Guards that exact regression.
        from posthog.temporal.ingestion_acceptance_test.schedule import (  # noqa: PLC0415
            create_ingestion_acceptance_test_schedule,
        )
        from posthog.temporal.schedule import schedules  # noqa: PLC0415 — heavy registry import, kept off module load

        assert create_ingestion_acceptance_test_schedule in schedules


class TestCreateSchedules:
    @pytest.fixture
    def temporal(self):
        existing: set[str] = set()
        with (
            patch.object(schedule_module, "a_schedule_exists", AsyncMock(side_effect=lambda _c, sid: sid in existing)),
            patch.object(schedule_module, "a_delete_schedule", AsyncMock()) as delete,
            patch.object(schedule_module, "_upsert_schedule", AsyncMock()) as upsert,
        ):
            yield existing, delete, upsert

    @staticmethod
    def _upserted(upsert: AsyncMock) -> list[str]:
        return [call.args[1] for call in upsert.await_args_list]

    @staticmethod
    def _deleted(delete: AsyncMock) -> list[str]:
        return [call.args[1] for call in delete.await_args_list]

    @pytest.mark.asyncio
    async def test_deletes_existing_turbo_schedule(self, temporal, monkeypatch) -> None:
        existing, delete, upsert = temporal
        existing.add(_lane_schedule_id("turbo"))
        monkeypatch.setenv("INGESTION_ACCEPTANCE_TEST_LANES", "main")

        await create_ingestion_acceptance_test_schedule(AsyncMock())

        assert self._deleted(delete) == [_lane_schedule_id("turbo")]
        assert self._upserted(upsert) == [_lane_schedule_id("main")]

    @pytest.mark.asyncio
    async def test_skips_retired_lane_still_listed_in_env(self, temporal, monkeypatch) -> None:
        existing, delete, upsert = temporal
        existing.add(_lane_schedule_id("turbo"))
        monkeypatch.setenv("INGESTION_ACCEPTANCE_TEST_LANES", "main,turbo")

        await create_ingestion_acceptance_test_schedule(AsyncMock())

        assert _lane_schedule_id("turbo") in self._deleted(delete)
        assert self._upserted(upsert) == [_lane_schedule_id("main")]

    @pytest.mark.asyncio
    async def test_only_retired_lanes_listed_does_not_fall_back_to_flat_schedule(self, temporal, monkeypatch) -> None:
        _, _, upsert = temporal
        monkeypatch.setenv("INGESTION_ACCEPTANCE_TEST_LANES", "turbo")

        await create_ingestion_acceptance_test_schedule(AsyncMock())

        assert self._upserted(upsert) == []

    @pytest.mark.asyncio
    async def test_no_delete_when_turbo_schedule_absent(self, temporal, monkeypatch) -> None:
        _, delete, upsert = temporal
        monkeypatch.delenv("INGESTION_ACCEPTANCE_TEST_LANES", raising=False)

        await create_ingestion_acceptance_test_schedule(AsyncMock())

        assert self._deleted(delete) == []
        assert self._upserted(upsert) == [SCHEDULE_ID]
