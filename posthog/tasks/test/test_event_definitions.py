from datetime import timedelta
from typing import Any

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from django.utils import timezone

import posthog.tasks.event_definitions as event_definitions_task
from posthog.models import ActivityLog, Team
from posthog.models.event_filter_config import EventFilterConfig, EventFilterMode
from posthog.tasks.event_definitions import (
    GIVE_UP_AFTER,
    RETRY_DELAY,
    SCHEDULED_DELETION_DELAY,
    TRIGGER_JOB_TYPE,
    delete_scheduled_event_definitions,
)

from products.event_definitions.backend.facade.api import get_definition_metadata, update_definition_metadata
from products.event_definitions.backend.facade.contracts import DefinitionMetadataChange
from products.event_definitions.backend.models import EventDefinition


def _drop_tree(event_name: str) -> dict:
    return {
        "type": "or",
        "children": [{"type": "condition", "field": "event_name", "operator": "exact", "value": event_name}],
    }


class TestDeleteScheduledEventDefinitions(ClickhouseTestMixin, BaseTest):
    def _scheduled_definition(self, due_since: timedelta = timedelta(minutes=5), **kwargs: Any) -> EventDefinition:
        scheduled_deletion_at = timezone.now() - due_since
        definition = EventDefinition.objects.create(
            team=self.team,
            project=self.project,
            name="spam_event",
            scheduled_deletion_at=scheduled_deletion_at,
            ingestion_stopped_at=scheduled_deletion_at - SCHEDULED_DELETION_DELAY,
            **kwargs,
        )
        self._set_hidden(definition, True)
        return definition

    def _set_hidden(self, definition: EventDefinition, hidden: bool) -> None:
        update_definition_metadata(
            "event",
            [definition.pk],
            lambda _current: DefinitionMetadataChange(metadata={"hidden": hidden}),
            updated_by_id=None,
        )

    def _assert_retried_later(self, definition: EventDefinition) -> None:
        definition.refresh_from_db()
        assert definition.scheduled_deletion_at is not None
        # Moved to the back of the queue, so it no longer blocks definitions that became due later
        assert definition.scheduled_deletion_at > timezone.now() + RETRY_DELAY - timedelta(minutes=1)

    def _drop_in(self, team: Team, event_name: str = "spam_event") -> None:
        EventFilterConfig.objects.create(team=team, mode=EventFilterMode.LIVE, filter_tree=_drop_tree(event_name))

    def _ingest(self, team: Team, ingested_ago: timedelta, timestamp_ago: timedelta = timedelta(0)) -> None:
        now = timezone.now()
        _create_event(
            team=team,
            event="spam_event",
            distinct_id="user",
            timestamp=now - timestamp_ago,
            _timestamp=now - ingested_ago,
        )
        flush_persons_and_events()

    def test_deletes_a_due_definition_and_logs_activity(self) -> None:
        definition = self._scheduled_definition()
        self._drop_in(self.team)

        delete_scheduled_event_definitions()

        assert not EventDefinition.objects.filter(pk=definition.pk).exists()
        log = ActivityLog.objects.get(team_id=self.team.id, scope="EventDefinition", item_id=str(definition.id))
        assert log.activity == "deleted"
        assert log.user is None
        assert log.detail is not None
        assert log.detail["name"] == "spam_event"
        assert log.detail["trigger"]["job_type"] == TRIGGER_JOB_TYPE

    def test_deletes_when_the_only_events_are_older_than_the_window(self) -> None:
        definition = self._scheduled_definition()
        self._drop_in(self.team)
        self._ingest(self.team, ingested_ago=timedelta(hours=3))

        delete_scheduled_event_definitions()

        assert not EventDefinition.objects.filter(pk=definition.pk).exists()

    def test_keeps_a_definition_that_is_not_due(self) -> None:
        definition = self._scheduled_definition(due_since=-timedelta(minutes=5))
        self._drop_in(self.team)

        delete_scheduled_event_definitions()

        assert EventDefinition.objects.filter(pk=definition.pk).exists()

    def test_tries_again_later_when_the_event_is_no_longer_dropped(self) -> None:
        definition = self._scheduled_definition()
        EventFilterConfig.objects.create(
            team=self.team, mode=EventFilterMode.DRY_RUN, filter_tree=_drop_tree("spam_event")
        )

        delete_scheduled_event_definitions()

        self._assert_retried_later(definition)

    def test_tries_again_later_when_an_event_arrived_recently(self) -> None:
        definition = self._scheduled_definition()
        self._drop_in(self.team)
        self._ingest(self.team, ingested_ago=timedelta(minutes=10))

        delete_scheduled_event_definitions()

        self._assert_retried_later(definition)

    def test_a_recent_backfill_of_old_events_blocks_the_delete(self) -> None:
        definition = self._scheduled_definition()
        self._drop_in(self.team)
        self._ingest(self.team, ingested_ago=timedelta(minutes=10), timestamp_ago=timedelta(days=60))

        delete_scheduled_event_definitions()

        self._assert_retried_later(definition)

    def test_tries_again_later_when_the_attempt_raises(self) -> None:
        definition = self._scheduled_definition()
        self._drop_in(self.team)

        with patch(
            "posthog.tasks.event_definitions._has_recent_events", side_effect=RuntimeError("ClickHouse is down")
        ):
            delete_scheduled_event_definitions()

        self._assert_retried_later(definition)

    def test_checks_every_environment_in_the_project(self) -> None:
        other_team = Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        definition = self._scheduled_definition()
        self._drop_in(self.team)
        self._drop_in(other_team)
        self._ingest(other_team, ingested_ago=timedelta(minutes=10))

        delete_scheduled_event_definitions()

        self._assert_retried_later(definition)

    def test_queries_each_environment_with_its_own_team_id(self) -> None:
        # The team_id routes a query to the team's ClickHouse cluster, so each environment needs its own query
        other_team = Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        self._scheduled_definition()
        self._drop_in(self.team)
        self._drop_in(other_team)

        with patch("posthog.tasks.event_definitions.sync_execute", return_value=[]) as execute:
            delete_scheduled_event_definitions()

        assert sorted(call.kwargs["team_id"] for call in execute.call_args_list) == sorted(
            [self.team.id, other_team.id]
        )

    def test_cancels_when_someone_unhid_the_event(self) -> None:
        definition = self._scheduled_definition()
        self._set_hidden(definition, False)
        self._drop_in(self.team)

        delete_scheduled_event_definitions()

        definition.refresh_from_db()
        assert definition.scheduled_deletion_at is None

    def test_a_cancel_keeps_a_schedule_set_after_the_run_read_the_definition(self) -> None:
        definition = self._scheduled_definition()
        self._set_hidden(definition, False)
        rescheduled_at = timezone.now() + SCHEDULED_DELETION_DELAY
        real_process = event_definitions_task._process

        def stop_again_then_process(read: EventDefinition, hidden: bool, now: Any) -> None:
            # Someone stops ingestion again after the run read the definition as unhidden
            EventDefinition.objects.filter(pk=definition.pk).update(scheduled_deletion_at=rescheduled_at)
            real_process(read, hidden, now)

        with patch.object(event_definitions_task, "_process", side_effect=stop_again_then_process):
            delete_scheduled_event_definitions()

        definition.refresh_from_db()
        assert definition.scheduled_deletion_at == rescheduled_at

    def test_gives_up_and_keeps_the_event_hidden(self) -> None:
        definition = self._scheduled_definition()
        definition.ingestion_stopped_at = timezone.now() - GIVE_UP_AFTER - timedelta(minutes=5)
        definition.save()

        delete_scheduled_event_definitions()

        definition.refresh_from_db()
        assert definition.scheduled_deletion_at is None
        assert get_definition_metadata("event", [definition.pk])[str(definition.pk)].hidden is True
