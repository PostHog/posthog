import uuid
from datetime import UTC, datetime, timedelta

import pytest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.alerts.backend.facade.contracts import CreatedAlert
from products.slack_app.backend.logic import recurring_nudge
from products.slack_app.backend.logic.feature_tips.state import FeatureTipsState, get_state, set_tips_enabled
from products.slack_app.backend.logic.recurring_nudge import (
    MAX_SHOWS,
    MAX_THREADS,
    RecurringNudgeKind,
    RecurringNudgeRequest,
    cites_insight,
    nudge_is_due,
    record_recurring_nudge_click,
    recurring_nudges_for_answer,
)
from products.slack_app.backend.models import SlackSettings

WORKSPACE = "T_NUDGE"
SLACK_USER = "U_ASKER"
SESSION = f"{WORKSPACE}:C1:1.1"
INSIGHT_ANSWER = 'Signups rose 12% last week. <insight id="aB3x9">Weekly signups</insight>'
NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)


class TestNudgeIsDue(SimpleTestCase):
    @parameterized.expand(
        [
            ("first_thread", {}, 1, True),
            ("opted_out_of_tips", {"opted_out_at": NOW}, 1, False),
            ("already_clicked", {"recurring_nudge": {"clicked_at": NOW - timedelta(days=2)}}, 1, False),
            (
                "shown_the_most_times",
                {"recurring_nudge": {"shown_count": MAX_SHOWS, "last_shown_at": NOW - timedelta(days=7)}},
                1,
                False,
            ),
            (
                "already_shown_in_this_thread",
                {
                    "recurring_nudge": {
                        "shown_count": 1,
                        "shown_in": [SESSION],
                        "last_shown_at": NOW - timedelta(days=7),
                    }
                },
                1,
                False,
            ),
            ("past_the_first_threads", {}, MAX_THREADS + 1, False),
            (
                "shown_less_than_a_day_ago",
                {
                    "recurring_nudge": {
                        "shown_count": 1,
                        "shown_in": ["other"],
                        "last_shown_at": NOW - timedelta(hours=1),
                    }
                },
                2,
                False,
            ),
            (
                "shown_a_day_ago_in_another_thread",
                {
                    "recurring_nudge": {
                        "shown_count": 1,
                        "shown_in": ["other"],
                        "last_shown_at": NOW - timedelta(hours=25),
                    }
                },
                2,
                True,
            ),
        ]
    )
    def test_nudge_is_due(self, _name: str, raw: dict, thread_count: int, expected: bool) -> None:
        state = FeatureTipsState.model_validate(raw)

        assert nudge_is_due(state, session_id=SESSION, thread_count=thread_count, now=NOW) is expected

    @parameterized.expand(
        [
            ("agent_tag", INSIGHT_ANSWER, True),
            ("older_tag_form", "See <insight>aB3x9</insight>", True),
            ("rewritten_link", "See [Weekly signups](https://us.posthog.com/project/1/insights/aB3x9)", True),
            ("no_insight", "Signups rose 12% last week.", False),
            ("dashboard_only", '<dashboard id="12">Growth</dashboard>', False),
        ]
    )
    def test_only_an_answer_that_cites_an_insight_qualifies(self, _name: str, answer: str, expected: bool) -> None:
        assert cites_insight(answer) is expected


@pytest.mark.django_db
class TestRecurringNudgesForAnswer:
    @pytest.fixture(autouse=True)
    def setup(self):
        organization = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=organization, name="Team")
        self.user = User.objects.create(email="asker@example.com", distinct_id="user-asker")
        OrganizationMembership.objects.create(user=self.user, organization=organization)
        self.integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id=WORKSPACE, sensitive_config={"access_token": "xoxb-test"}
        )
        with (
            patch.object(recurring_nudge, "is_slack_app_recurring_nudge_enabled", return_value=True) as self.flag,
            patch.object(recurring_nudge, "capture_slack_event") as self.capture,
        ):
            yield

    def _answer(self, *, session: str = SESSION, answer: str = INSIGHT_ANSWER, linked: bool = True) -> list:
        return recurring_nudges_for_answer(
            RecurringNudgeRequest(
                integration=self.integration,
                slack_user_id=SLACK_USER,
                posthog_user=self.user if linked else None,
                session_id=session,
                answer_markdown=answer,
            )
        )

    def test_flag_off_changes_nothing(self):
        self.flag.return_value = False

        assert self._answer() == []
        assert not SlackSettings.objects.filter(slack_workspace_id=WORKSPACE, slack_user_id=SLACK_USER).exists()

    def test_shows_both_nudges_once_per_thread(self):
        assert [nudge.kind for nudge in self._answer()] == [RecurringNudgeKind.SCHEDULE, RecurringNudgeKind.ALERT]
        assert self._answer() == []

        nudge = get_state(WORKSPACE, SLACK_USER).recurring_nudge
        assert nudge.shown_count == 1
        assert nudge.shown_in == [SESSION]

    @parameterized.expand(
        [
            ("opted_out_of_tips", {}, True),
            ("answer_without_an_insight", {"answer": "Signups rose 12% last week."}, False),
            ("no_linked_posthog_user", {"linked": False}, False),
        ]
    )
    def test_skips_without_asking_the_flag(self, _name, answer_kwargs, opted_out):
        if opted_out:
            set_tips_enabled(WORKSPACE, SLACK_USER, False)

        assert self._answer(**answer_kwargs) == []
        self.flag.assert_not_called()

    @parameterized.expand(
        [
            ("subscription_after_the_click", True, timedelta(minutes=5), "subscription"),
            ("alert_after_the_click", False, timedelta(minutes=5), "alert"),
            ("alert_from_before_the_click", False, -timedelta(days=3), None),
        ]
    )
    def test_a_click_converts_once_when_the_agent_creates_the_object(
        self, _name, subscription_created, alert_offset, expected_created
    ):
        record_recurring_nudge_click(
            self.integration,
            slack_user_id=SLACK_USER,
            posthog_user=self.user,
            kind=RecurringNudgeKind.SCHEDULE,
            session_id=SESSION,
            trace_id="trace-1",
        )
        clicked_at = get_state(WORKSPACE, SLACK_USER).recurring_nudge.clicked_at
        assert clicked_at is not None
        alert = CreatedAlert(
            id=uuid.uuid4(), team_id=self.team.id, name="Signups", created_at=clicked_at + alert_offset
        )
        self.capture.reset_mock()

        with (
            patch(
                "products.subscriptions.backend.facade.api.user_created_subscription_since",
                return_value=subscription_created,
            ),
            patch("products.alerts.backend.facade.api.enabled_alerts_created_by", return_value=[alert]),
        ):
            # The second answer in the thread comes after the agent created the object too.
            self._answer(answer="Done.")
            self._answer(answer="Anything else?")

        converted = [
            call for call in self.capture.call_args_list if call.args[1] == "slack app recurring nudge converted"
        ]
        if expected_created is None:
            assert converted == []
            assert get_state(WORKSPACE, SLACK_USER).recurring_nudge.converted_at is None
        else:
            assert len(converted) == 1
            assert converted[0].kwargs["created"] == expected_created
            assert converted[0].kwargs["nudge_kind"] == RecurringNudgeKind.SCHEDULE.value
            assert get_state(WORKSPACE, SLACK_USER).recurring_nudge.converted_at is not None
