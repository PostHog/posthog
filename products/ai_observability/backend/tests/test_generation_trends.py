from uuid import UUID

from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

import numpy as np

from products.ai_observability.backend.logic.clustering.generation_trends import describe_groups, match_groups
from products.ai_observability.backend.logic.clustering.trend_config import enabled_jobs


class TestGenerationTrends(TestCase):
    def test_two_local_groups_can_continue_one_trend_and_noise_stays_unassigned(self):
        vectors = np.asarray([[1, 0], [0.99, 0.01], [0, 1], [-1, 0]])
        groups = describe_groups(["a", "b", "c", "d"], ["A", "B", "C", "D"], vectors, np.array([0, 1, 2, -1]))
        self.assertEqual(match_groups({3: np.array([1, 0])}, groups, "2026-01-02", next_number=9), [3, 3, 9])
        self.assertEqual([group.members for group in groups], [["a"], ["b"], ["c"]])

    def test_retired_numbers_are_not_reused(self):
        groups = describe_groups(["a"], ["A"], np.array([[1, 0]]), np.array([0]))
        self.assertEqual(match_groups({}, groups, "2026-01-02", next_number=6), [6])

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("products.ai_observability.backend.logic.clustering.trend_config.posthoganalytics.get_feature_flag_result")
    def test_flag_limits_work_to_the_selected_region_project_and_job(self, flag):
        job = UUID(int=1)
        flag.return_value.payload = {"EU": {"1": [str(job)]}, "US": {"2": [str(job), "invalid"], "3": False}}
        flag.return_value.enabled = True
        self.assertEqual(enabled_jobs(), {(2, job)})
        flag.return_value.enabled = False
        self.assertEqual(enabled_jobs(), set())
