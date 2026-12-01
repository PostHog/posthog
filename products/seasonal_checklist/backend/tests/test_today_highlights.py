from types import SimpleNamespace
from typing import cast

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models import Team, User

from products.seasonal_checklist.backend.facade.today_highlights import SEASONAL_FACTS

TEAM = cast(Team, SimpleNamespace(id=1))
USER = cast(User, SimpleNamespace(id=2))


class TestHasNewIssueAlert(SimpleTestCase):
    @parameterized.expand(
        [
            ("enabled alert on new issues", True, ["issue_created"], True, True),
            ("native alerts switched off", True, ["issue_created"], False, False),
            ("disabled alert", False, ["issue_created"], True, False),
            ("alert on reopened issues only", True, ["issue_reopened"], True, False),
        ]
    )
    def test_has_new_issue_alert(
        self, _name: str, enabled: bool, triggers: list[str], native_on: bool, expected: bool
    ) -> None:
        module = "products.seasonal_checklist.backend.facade.api"
        with (
            patch(f"{module}.list_alerts", return_value=[SimpleNamespace(enabled=enabled, triggers=triggers)]),
            patch(f"{module}.native_alerts_enabled", return_value=native_on),
        ):
            assert SEASONAL_FACTS["has_new_issue_alert"](TEAM, USER) is expected
