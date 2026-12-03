from typing import Any

from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from posthoganalytics import Client

from products.experiments.backend.recalculation.kill_switch import (
    RECALCULATION_PAUSED_FEATURE_FLAG,
    recalculation_enabled,
    team_recalculation_paused,
)


class TestRecalculationEnabled(SimpleTestCase):
    def test_a_failed_setting_read_counts_as_enabled(self):
        with patch(
            "products.experiments.backend.recalculation.kill_switch.get_instance_setting",
            side_effect=OperationalError("connection lost"),
        ):
            assert recalculation_enabled() is True


class TestTeamRecalculationPaused(SimpleTestCase):
    def _client_holding_pause_for_us_team_2(self) -> Client:
        client = Client(
            project_api_key="test-key",
            personal_api_key="test-personal-key",
            host="http://localhost:8000",
            poll_interval=99999,
            send=False,
            enable_exception_autocapture=False,
        )
        client.feature_flags = [
            {
                "id": 1,
                "key": RECALCULATION_PAUSED_FEATURE_FLAG,
                "active": True,
                "filters": {
                    "aggregation_group_type_index": 0,
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {"group_type_index": 0, "key": "id", "value": "2", "operator": "exact"},
                                {"group_type_index": 0, "key": "region", "value": "US", "operator": "exact"},
                            ],
                        }
                    ],
                },
            }
        ]
        client.group_type_mapping = {"0": "project"}
        return client

    @parameterized.expand(
        [
            ("the_targeted_team", "US", 2, True),
            ("another_team_in_the_region", "US", 3, False),
            ("the_same_team_id_in_another_region", "EU", 2, False),
        ]
    )
    def test_a_project_and_region_condition_pauses_only_that_team(
        self, _name: str, instance_region: str, team_id: int, expected: bool
    ):
        client = self._client_holding_pause_for_us_team_2()

        with (
            override_settings(CLOUD_DEPLOYMENT=instance_region),
            patch("posthoganalytics.feature_enabled", client.feature_enabled),
        ):
            assert team_recalculation_paused(team_id) is expected

    def test_a_failed_flag_read_counts_as_not_paused(self):
        def fail(*_args: Any, **_kwargs: Any) -> bool:
            raise ConnectionError("flag definitions unavailable")

        with patch("posthoganalytics.feature_enabled", side_effect=fail):
            assert team_recalculation_paused(2) is False
