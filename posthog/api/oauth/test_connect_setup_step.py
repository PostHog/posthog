from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.api.oauth.connect_setup_step import is_setup_step_candidate
from posthog.models.user import OnboardingSkippedReason

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SIGNUP_ORGANIZATION_ID = uuid4()


class TestSetupStepCandidate(SimpleTestCase):
    @parameterized.expand(
        [
            ("new_connector_signup", {}, True),
            ("signed_up_at_the_window_edge", {"date_joined": NOW - timedelta(hours=24)}, True),
            ("signed_up_before_the_window", {"date_joined": NOW - timedelta(hours=24, seconds=1)}, False),
            ("connecting_something_other_than_the_mcp_server", {"connects_posthog_mcp": False}, False),
            ("signed_up_on_the_web", {"onboarding_skipped_reason": None}, False),
            (
                "signed_up_through_a_device_login",
                {"onboarding_skipped_reason": OnboardingSkippedReason.DEVICE_LOGIN},
                False,
            ),
            ("skipped_onboarding_in_the_app", {"onboarding_skipped_reason": OnboardingSkippedReason.LATER}, False),
            ("moved_to_another_organization", {"current_organization_id": uuid4()}, False),
            ("signup_organization_unknown", {"signup_organization_id": None, "current_organization_id": None}, False),
        ]
    )
    def test_is_setup_step_candidate(self, _name: str, overrides: dict[str, Any], expected: bool) -> None:
        values: dict[str, Any] = {
            "connects_posthog_mcp": True,
            "onboarding_skipped_reason": OnboardingSkippedReason.CONNECTOR,
            "signup_organization_id": SIGNUP_ORGANIZATION_ID,
            "current_organization_id": SIGNUP_ORGANIZATION_ID,
            "date_joined": NOW - timedelta(minutes=5),
            "now": NOW,
            **overrides,
        }
        self.assertEqual(is_setup_step_candidate(**values), expected)
