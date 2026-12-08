from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, _create_person, flush_persons_and_events
from unittest.mock import patch

from posthog.hogql import ast

from products.workflows.backend.facade.contracts import AudienceSize
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services.ab_test_pilot_gate import _outcome_expr, pilot_expected_outcomes

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)


@time_machine.travel(NOW, tick=False)
class TestPilotGate(ClickhouseTestMixin, BaseTest):
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_test_pilot_gate.get_audience_size")
    def test_expects_an_arm_to_reach_the_share_of_recent_recipients_who_clicked_within_the_deadline(
        self, audience, _dispatch
    ):
        # The send dedupes and caps its audience, so an arm is 10% of the capped 10,000.
        audience.return_value = AudienceSize(affected=20_000, total=30_000, limit=10_000, dedupe_key="email")
        broadcast = HogFlow.objects.create(team=self.team, name="Last week", origin_product="broadcasts")
        sent_at = NOW - timedelta(days=3)
        # Of ten recipients, two click within four hours. One clicks too late, and one clicks another workflow's email.
        clicks = {0: timedelta(hours=1), 1: timedelta(hours=3), 2: timedelta(hours=6)}
        for index in range(10):
            person = _create_person(team=self.team, distinct_ids=[f"person-{index}"])
            props = {"$workflow_id": str(broadcast.id), "$workflow_invocation_id": f"first-{index}"}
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
            if index == 2:
                # A second issue to the same person is its own send, and its click lands in its own window.
                for event, delay in (
                    ("$workflows_email_sent", timedelta(days=1)),
                    ("$workflows_email_link_clicked", timedelta(days=1, hours=1)),
                ):
                    _create_event(
                        team=self.team,
                        event=event,
                        distinct_id=f"person-{index}",
                        person_id=person.uuid,
                        properties={**props, "$workflow_invocation_id": f"second-{index}"},
                        timestamp=sent_at + delay,
                    )
            if index == 5:
                # A send that overlaps the first one's window doesn't take its click too.
                _create_event(
                    team=self.team,
                    event="$workflows_email_sent",
                    distinct_id=f"person-{index}",
                    person_id=person.uuid,
                    properties={**props, "$workflow_invocation_id": f"second-{index}"},
                    timestamp=sent_at + timedelta(minutes=30),
                )
                _create_event(
                    team=self.team,
                    event="$workflows_email_link_clicked",
                    distinct_id=f"person-{index}",
                    person_id=person.uuid,
                    properties=props,
                    timestamp=sent_at + timedelta(hours=1),
                )
            if index == 4:
                # A send whose deadline has not passed yet is left out.
                _create_event(
                    team=self.team,
                    event="$workflows_email_sent",
                    distinct_id=f"person-{index}",
                    person_id=person.uuid,
                    properties=props,
                    timestamp=NOW - timedelta(hours=1),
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

        # Four of twelve closed sends had their own click within four hours.
        assert expected == 333

    def test_matches_an_action_goal_by_its_id(self):
        expr = _outcome_expr(self.team, {"kind": "ActionsNode", "id": "7"})

        assert isinstance(expr, ast.And)
        assert expr.exprs[1] == ast.Call(name="matchesAction", args=[ast.Constant(value=7)])
