from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, _create_person, flush_persons_and_events
from unittest.mock import patch

from products.feature_flags.backend.user_blast_radius import BlastRadiusResult
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services.ab_test_pilot_gate import pilot_expected_outcomes

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)


@time_machine.travel(NOW, tick=False)
class TestPilotGate(ClickhouseTestMixin, BaseTest):
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_test_pilot_gate.get_person_audience_count_v2")
    def test_expects_an_arm_to_reach_the_share_of_recent_recipients_who_clicked_within_the_deadline(
        self, audience, _dispatch
    ):
        audience.return_value = BlastRadiusResult(affected=10_000, total=10_000)
        broadcast = HogFlow.objects.create(team=self.team, name="Last week", origin_product="broadcasts")
        HogFlowBatchJob.objects.create(team=self.team, hog_flow=broadcast, filters={})
        sent_at = NOW - timedelta(days=3)
        # Of ten recipients, two click within four hours. One clicks too late, and one clicks another workflow's email.
        clicks = {0: timedelta(hours=1), 1: timedelta(hours=3), 2: timedelta(hours=6)}
        for index in range(10):
            person = _create_person(team=self.team, distinct_ids=[f"person-{index}"])
            props = {"$workflow_id": str(broadcast.id)}
            _create_event(
                team=self.team,
                event="$workflows_email_sent",
                distinct_id=f"person-{index}",
                person_id=person.uuid,
                properties=props,
                timestamp=sent_at,
            )
            if index in clicks:
                _create_event(
                    team=self.team,
                    event="$workflows_email_link_clicked",
                    distinct_id=f"person-{index}",
                    person_id=person.uuid,
                    properties=props,
                    timestamp=sent_at + clicks[index],
                )
            if index == 3:
                _create_event(
                    team=self.team,
                    event="$workflows_email_link_clicked",
                    distinct_id=f"person-{index}",
                    person_id=person.uuid,
                    properties={"$workflow_id": "another"},
                    timestamp=sent_at + timedelta(hours=1),
                )
        flush_persons_and_events()

        expected = pilot_expected_outcomes(
            self.team,
            audience_filters={"properties": []},
            series={"kind": "EventsNode", "event": "$workflows_email_link_clicked", "properties": []},
            per_send=True,
            deadline_hours=4,
            user=self.user,
        )

        assert expected == 200
