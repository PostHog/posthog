from datetime import UTC, datetime, timedelta

import time_machine
from unittest.mock import ANY, MagicMock, patch

from django.core.cache import cache
from django.utils import timezone

import numpy as np
import requests
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.llm.system_one import NoulAnswer, SystemOneResult
from posthog.models.utils import uuid7

from products.access_control.backend.models.access_control import AccessControl
from products.experiments.backend.facade.testing import hide_experiment_from_access_filter
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.models.replay_scanner_semantics import ReplayScannerSearchTheme
from products.replay_vision.backend.search import ObservationMatch
from products.replay_vision.backend.semantic_space import SEMANTIC_DIMENSIONS, pack
from products.replay_vision.backend.tests.helpers import (
    _VisionAPITestCase,
    create_experiment,
    snapshot_for as _snapshot_for,
)

_FROZEN_TIME = datetime(2026, 11, 18, 14, 0, tzinfo=UTC)


@time_machine.travel(_FROZEN_TIME, tick=False)
class TestObservationSearchAction(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        # Query vectors are cached by text, so a mocked embedding must not leak between tests.
        cache.clear()
        self.scanner = self._create_scanner(name="searchable")

    @property
    def search_url(self) -> str:
        return f"/api/environments/{self.team.id}/vision/observations/search/"

    def _create_succeeded_observation(self, session_id: str, scanner: ReplayScanner | None = None) -> ReplayObservation:
        scanner = scanner or self.scanner
        observation = ReplayObservation.objects.create(
            scanner=scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
        )
        ReplayObservation.objects.filter(pk=observation.id).update(
            status=ObservationStatus.SUCCEEDED, completed_at=timezone.now()
        )
        return observation

    @parameterized.expand(
        [
            ("missing_q", ""),
            ("limit_above_cap", "?q=checkout&limit=51"),
            ("unknown_verdict", "?q=checkout&verdict=yes,maybe"),
            ("min_score_above_max_score", "?q=checkout&min_score=5&max_score=1"),
            ("nan_score", "?q=checkout&min_score=nan"),
            ("infinite_score", "?q=checkout&max_score=inf"),
            ("unparsable_date", "?q=checkout&date_from=last%20week"),
        ]
    )
    def test_search_rejects_bad_params(self, _name: str, query_string: str) -> None:
        resp = self.client.get(f"{self.search_url}{query_string}")
        self.assertEqual(resp.status_code, 400)

    @patch("products.replay_vision.backend.search.rank_observations", return_value=[])
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_date_bounds_reach_the_ranking_filters(self, mock_embed: MagicMock, mock_rank: MagicMock) -> None:
        mock_embed.return_value = MagicMock(embedding=[0.1])
        resp = self.client.get(f"{self.search_url}?q=anything&date_from=-7d&date_to=2026-09-01")
        self.assertEqual(resp.status_code, 200, resp.json())
        filters = mock_rank.call_args[0][4]
        self.assertIsNotNone(filters.date_from)
        # A date-only upper bound covers its whole day, like the observation list filter.
        self.assertEqual((filters.date_to.hour, filters.date_to.minute, filters.date_to.second), (23, 59, 59))

        # `now` is an accepted upper bound here too, and reaches the filters as the current time.
        before = timezone.now()
        resp = self.client.get(f"{self.search_url}?q=anything&date_from=-7d&date_to=now")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertGreaterEqual(mock_rank.call_args[0][4].date_to, before)

    @patch("products.replay_vision.backend.search.rank_observations", return_value=[])
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_reuses_the_query_vector_for_a_repeated_query(self, mock_embed: MagicMock, _rank: MagicMock) -> None:
        mock_embed.return_value = MagicMock(embedding=[0.1])
        for _ in range(2):
            self.assertEqual(self.client.get(f"{self.search_url}?q=same words").status_code, 200)
        mock_embed.assert_called_once()

    @patch("products.replay_vision.backend.search.rank_observations")
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_returns_results_in_rank_order(self, mock_embed: MagicMock, mock_rank: MagicMock) -> None:
        first = self._create_succeeded_observation("sess-1")
        second = self._create_succeeded_observation("sess-2")
        mock_embed.return_value = MagicMock(embedding=[0.1, 0.2])
        # A ranked id with no readable row must be skipped, not 500 or leak.
        mock_rank.return_value = [
            ObservationMatch(observation_id=str(second.id), distance=0.1, matched_content="user rage-clicked"),
            ObservationMatch(observation_id=str(uuid7()), distance=0.2, matched_content=""),
            ObservationMatch(observation_id=str(first.id), distance=0.3, matched_content=""),
        ]

        resp = self.client.get(f"{self.search_url}?q=confused users")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(
            [(r["observation"]["id"], r["distance"], r["matched_content"]) for r in resp.json()["results"]],
            [(str(second.id), 0.1, "user rage-clicked"), (str(first.id), 0.3, "")],
        )
        self.assertFalse(resp.json()["truncated"])

    @patch("products.replay_vision.backend.search.RERANK_CANDIDATES", 2)
    @patch("products.replay_vision.backend.search_rerank.build_system_one_client")
    @patch("products.replay_vision.backend.search.rank_observations")
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_reranks_only_readable_results(
        self, mock_embed: MagicMock, mock_rank: MagicMock, mock_client: MagicMock
    ) -> None:
        first = self._create_succeeded_observation("sess-1")
        second = self._create_succeeded_observation("sess-2")
        tail = self._create_succeeded_observation("sess-3")
        ReplayObservation.objects.filter(pk=second.id).update(scanner_result={"model_output": {"reasoning": "exact"}})
        mock_embed.return_value = MagicMock(embedding=[0.1])
        mock_rank.return_value = [
            ObservationMatch(observation_id=str(first.id), distance=0.1, matched_content="topic only"),
            ObservationMatch(observation_id=str(uuid7()), distance=0.2, matched_content="unreadable"),
            ObservationMatch(observation_id=str(second.id), distance=0.3, matched_content="bare tag"),
            ObservationMatch(observation_id=str(tail.id), distance=0.4, matched_content="past the head"),
        ]
        sent_texts: list[str] = []

        def decide(*, state: dict, questions: dict) -> SystemOneResult:
            texts = [state["observations"][f"o{i}"] for i in range(len(questions))]
            sent_texts.extend(texts)
            return SystemOneResult(
                model="jev",
                answers={f"q{i}": NoulAnswer(probability=0.9 if t == "exact" else 0.1) for i, t in enumerate(texts)},
                input_tokens=1,
            )

        mock_client.return_value.decide.side_effect = decide

        resp = self.client.get(f"{self.search_url}?q=confused users")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(
            [r["observation"]["id"] for r in resp.json()["results"]], [str(second.id), str(first.id), str(tail.id)]
        )
        self.assertTrue(resp.json()["reranked"])
        self.assertEqual(sorted(sent_texts), ["exact", "topic only"])

    @patch("products.replay_vision.backend.search.rank_observations")
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_overfetches_then_slices_to_limit_and_flags_truncation(
        self, mock_embed: MagicMock, mock_rank: MagicMock
    ) -> None:
        first = self._create_succeeded_observation("sess-1")
        second = self._create_succeeded_observation("sess-2")
        mock_embed.return_value = MagicMock(embedding=[0.1])
        # The best-ranked id hydrates to nothing readable; the over-fetched tail must fill the response
        # up to `limit`, and the extra readable row must be cut, not returned.
        mock_rank.return_value = [
            ObservationMatch(observation_id=str(uuid7()), distance=0.1, matched_content=""),
            ObservationMatch(observation_id=str(first.id), distance=0.2, matched_content=""),
            ObservationMatch(observation_id=str(second.id), distance=0.3, matched_content=""),
        ]

        resp = self.client.get(f"{self.search_url}?q=confused users&limit=1")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertGreater(mock_rank.call_args[0][3], 1)
        self.assertEqual([r["observation"]["id"] for r in resp.json()["results"]], [str(first.id)])
        self.assertTrue(resp.json()["truncated"])

    @patch("products.replay_vision.backend.search.rank_observations")
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_drops_rows_whose_snapshot_experiment_is_restricted(
        self, mock_embed: MagicMock, mock_rank: MagicMock
    ) -> None:
        experiment = create_experiment(self.team, "restricted-flag")
        targeted = self._create_scanner(
            name="was-targeted", experiment_targeting={"experiment_id": experiment.id, "variant": "test"}
        )
        restricted = self._create_succeeded_observation("sess-restricted", scanner=targeted)
        # Clear the targeting so the scanner passes the scanner gate. The row's snapshot must still block it.
        targeted.experiment_targeting = None
        targeted.save(update_fields=["experiment_targeting"])
        visible = self._create_succeeded_observation("sess-visible")
        mock_embed.return_value = MagicMock(embedding=[0.1])
        mock_rank.return_value = [
            ObservationMatch(observation_id=str(restricted.id), distance=0.1, matched_content=""),
            ObservationMatch(observation_id=str(visible.id), distance=0.2, matched_content=""),
        ]

        with hide_experiment_from_access_filter(experiment.id):
            resp = self.client.get(f"{self.search_url}?q=anything")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([r["observation"]["id"] for r in resp.json()["results"]], [str(visible.id)])

    @patch("products.replay_vision.backend.search.rank_observations", return_value=[])
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_hides_scanner_targeting_a_restricted_experiment(
        self, mock_embed: MagicMock, mock_rank: MagicMock
    ) -> None:
        experiment = create_experiment(self.team, "restricted-flag")
        denied = self._create_scanner(
            name="targeted", experiment_targeting={"experiment_id": experiment.id, "variant": "test"}
        )
        mock_embed.return_value = MagicMock(embedding=[0.1])

        with hide_experiment_from_access_filter(experiment.id):
            scoped = self.client.get(f"{self.search_url}?q=anything&scanner_id={denied.id}")
            cross = self.client.get(f"{self.search_url}?q=anything")

        # Not-found rather than 403, so the response never leaks the experiment's existence.
        self.assertEqual(scoped.status_code, 404)
        self.assertEqual(cross.status_code, 200)
        searched_scanner_ids = mock_rank.call_args[0][1]
        self.assertNotIn(str(denied.id), searched_scanner_ids)
        self.assertIn(str(self.scanner.id), searched_scanner_ids)

    # `generate_embedding` posts through a `requests` session, so its transport failures are the
    # `requests` exceptions — an `httpx` mock here would exercise a handler that can never fire.
    @parameterized.expand(
        [
            ("unreachable", requests.ConnectionError("embedding service down")),
            ("slow", requests.Timeout("embedding service down")),
            ("failing", requests.HTTPError("boom", response=MagicMock(status_code=502))),
        ]
    )
    def test_search_returns_503_when_embedding_unavailable(self, _name: str, exception: Exception) -> None:
        with patch(
            "products.replay_vision.backend.search.generate_embedding",
            side_effect=exception,
        ):
            resp = self.client.get(f"{self.search_url}?q=anything")
        self.assertEqual(resp.status_code, 503)

    @patch("products.replay_vision.backend.api.observations.is_ai_data_processing_approved", return_value=False)
    def test_search_returns_400_when_ai_consent_is_off(self, _mock_consent: MagicMock) -> None:
        resp = self.client.get(f"{self.search_url}?q=anything")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "ai_data_processing_not_approved")

    def test_search_with_unknown_scanner_returns_404(self) -> None:
        resp = self.client.get(f"{self.search_url}?q=anything&scanner_id={uuid7()}")
        self.assertEqual(resp.status_code, 404)

    # Guards the wiring, not the rate: the action-level `throttle_classes` must actually reach
    # `get_throttles()`, or the endpoint ships with no throttle at all.
    @patch("posthog.rate_limit.ReplayVisionSearchBurstRateThrottle.rate", new="2/minute")
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch("products.replay_vision.backend.search.rank_observations", return_value=[])
    @patch("products.replay_vision.backend.search.generate_embedding")
    def test_search_is_rate_limited(
        self, mock_embed: MagicMock, _mock_rank: MagicMock, _mock_enabled: MagicMock
    ) -> None:
        cache.clear()
        mock_embed.return_value = MagicMock(embedding=[0.1])
        for _ in range(2):
            self.assertEqual(self.client.get(f"{self.search_url}?q=anything").status_code, 200)

        self.assertEqual(self.client.get(f"{self.search_url}?q=anything").status_code, 429)


class TestSearchSuggestionsAction(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.checkout = self._create_scanner(name="checkout")
        self.signup = self._create_scanner(name="signup")
        now = timezone.now()
        stories = np.eye(SEMANTIC_DIMENSIONS, dtype=np.float32)
        near_coupon = stories[0] + 0.1 * stories[5]
        for scanner, label, members, last_member_at, direction in [
            (self.checkout, "coupon rejected", 10, now, stories[0]),
            (self.checkout, "card declined", 8, now, stories[1]),
            (self.checkout, "address form loops", 6, now, stories[2]),
            (self.checkout, "", 20, now, stories[3]),
            (self.checkout, "old checkout crash", 50, now - timedelta(days=31), stories[4]),
            (self.signup, "discount code refused", 9, now, near_coupon),
            (self.signup, "email never arrives", 7, now, stories[6]),
        ]:
            ReplayScannerSearchTheme.objects.for_team(self.team.id).create(
                team=self.team,
                scanner=scanner,
                vector_sum=pack(direction * members),
                member_count=members,
                name=label,
                last_member_at=last_member_at,
            )

    @property
    def url(self) -> str:
        return f"/api/environments/{self.team.id}/vision/observations/search_suggestions/"

    @parameterized.expand(
        [
            (
                "cross_scanner_caps_each_scanner_and_drops_the_same_story",
                None,
                ["coupon rejected", "card declined", "email never arrives"],
            ),
            ("one_scanner", "checkout", ["coupon rejected", "card declined", "address form loops"]),
        ]
    )
    def test_suggestions_are_the_largest_active_named_themes(
        self, _name: str, scanner: str | None, expected: list[str]
    ) -> None:
        query = f"?scanner_id={self.checkout.id}" if scanner else ""
        resp = self.client.get(f"{self.url}{query}")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"queries": expected})

    @parameterized.expand(
        [
            (
                "cross_scanner_drops_the_unreadable_scanner",
                "",
                200,
                ["coupon rejected", "card declined", "address form loops"],
            ),
            ("unreadable_scanner_is_not_found", "signup", 404, None),
        ]
    )
    def test_suggestions_never_name_a_scanner_the_viewer_cannot_read(
        self, _name: str, scanner: str, status: int, expected: list[str] | None
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team, resource="replay_scanner", resource_id=str(self.signup.id), access_level="none"
        )

        resp = self.client.get(f"{self.url}?scanner_id={self.signup.id}" if scanner else self.url)

        self.assertEqual(resp.status_code, status)
        if expected is not None:
            self.assertEqual(resp.json(), {"queries": expected})

    @parameterized.expand([("ai_processing_on", True), ("ai_processing_off", False)])
    @patch("products.replay_vision.backend.api.observations.warm_query_vectors")
    def test_a_view_warms_the_suggestions_only_with_ai_processing_on(
        self, _name: str, approved: bool, mock_warm: MagicMock
    ) -> None:
        self.organization.is_ai_data_processing_approved = approved
        self.organization.save()

        resp = self.client.post(
            f"/api/environments/{self.team.id}/vision/observations/search_viewed/",
            {"scanner_id": str(self.signup.id)},
        )

        self.assertEqual(resp.status_code, 204)
        if approved:
            mock_warm.assert_called_once_with(ANY, ["discount code refused", "email never arrives"])
        else:
            mock_warm.assert_not_called()
