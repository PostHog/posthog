import json
import math
import time
import uuid
import asyncio
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import OperationalError, connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from asgiref.sync import async_to_sync
from confluent_kafka import KafkaException
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.models import Team

from products.replay_vision.backend.embeddings import (
    EMBEDDING_DOCUMENT_TYPE,
    EMBEDDING_PRODUCT,
    OBSERVATION_EMBEDDING_MODEL,
)
from products.replay_vision.backend.highlight_feed_groups import feed_group_cache
from products.replay_vision.backend.highlight_rank.rank_store import RankRequest
from products.replay_vision.backend.highlight_rank_consumer import HighlightRankConsumer, parse_rank_request
from products.replay_vision.backend.highlight_semantics import assign_semantics_batch
from products.replay_vision.backend.models.replay_highlight_feed import ReplayHighlightFeedState
from products.replay_vision.backend.models.replay_observation import ObservationTrigger, ReplayObservation
from products.replay_vision.backend.models.replay_observation_rank import RankCategory, ReplayObservationRank
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerType
from products.replay_vision.backend.models.replay_scanner_semantics import (
    ReplayScannerFeedGroup,
    ReplayScannerSemanticCenter,
)
from products.replay_vision.backend.tests.helpers import axis_anchors, set_rank, snapshot_for

_HIGHLIGHT_RANK = "products.replay_vision.backend.highlight_rank"
_CONSUMER = "products.replay_vision.backend.highlight_rank_consumer"


def _result_message(
    *,
    team_id: int = 7,
    observation_id: str = "obs-1",
    scanner_id: str | None = "scanner-1",
    product: str = EMBEDDING_PRODUCT,
    outcome: str = "success",
    vector: list[float] | None = None,
) -> bytes:
    result: dict[str, Any] = {"model": OBSERVATION_EMBEDDING_MODEL.value, "outcome": outcome}
    if outcome == "success":
        result["embedding"] = [1.0, 0.1, 0.0] if vector is None else vector
    else:
        result["error"] = "provider refused"
    return json.dumps(
        {
            "team_id": team_id,
            "product": product,
            "document_type": EMBEDDING_DOCUMENT_TYPE,
            "rendering": "reasoning",
            "document_id": observation_id,
            "timestamp": "2026-10-24T12:00:00Z",
            "content": "the payment form errored",
            "models": [OBSERVATION_EMBEDDING_MODEL.value],
            "metadata": {} if scanner_id is None else {"scanner_id": scanner_id},
            "results": [result],
        },
        separators=(",", ":"),
    ).encode()


class TestParseRankRequest(SimpleTestCase):
    def test_reads_an_observation_result(self) -> None:
        assert parse_rank_request(_result_message()) == RankRequest(
            team_id=7, scanner_id="scanner-1", observation_id="obs-1", vector=[1.0, 0.1, 0.0]
        )

    @parameterized.expand(
        [
            ("another_product", _result_message(product="error-tracking")),
            ("failed_embedding", _result_message(outcome="failure")),
            ("no_scanner", _result_message(scanner_id=None)),
            ("zero_vector", _result_message(vector=[0.0, 0.0, 0.0])),
            ("not_json", b'{"document_type":"replay-observation"'),
        ]
    )
    def test_skips_what_it_cannot_rank(self, _name: str, value: bytes) -> None:
        assert parse_rank_request(value) is None


class TestHighlightRankConsumer(BaseTest):
    _ANCHORS = axis_anchors()

    def _observation(self, scanner: ReplayScanner, session_id: str, **overrides: Any) -> ReplayObservation:
        return ReplayObservation.objects.create(
            scanner=scanner,
            team_id=scanner.team_id,
            session_id=session_id,
            triggered_by=ObservationTrigger.ON_DEMAND,
            scanner_snapshot=snapshot_for(scanner),
            **overrides,
        )

    @parameterized.expand(
        [
            ("issue_row_gets_a_rank_and_a_feed_group", None, False, None, "ranked", RankCategory.FAILURE),
            ("ranking_failure_leaves_no_rank", None, False, RuntimeError("cache down"), "failed", None),
            # The rank and its group are both in place, so the redelivery never takes the scanner's centre lock.
            ("redelivery_keeps_the_current_rank", "struggle", True, None, "already_ranked", RankCategory.STRUGGLE),
            (
                "redelivery_groups_a_rank_still_without_one",
                "struggle",
                False,
                None,
                "already_ranked",
                RankCategory.STRUGGLE,
            ),
            ("deleted_observation_is_skipped", None, False, None, "missing", None),
        ]
    )
    def test_ranks_the_observation_in_a_result(
        self,
        _name: str,
        existing_category: str | None,
        existing_group: bool,
        anchor_error: Exception | None,
        outcome: str,
        expected_category: int | None,
    ) -> None:
        scanner = ReplayScanner.objects.create(
            team=self.team,
            name="s",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        observation = self._observation(scanner, "sess-new")
        kept_group = uuid.uuid4() if existing_group else None
        if existing_category:
            set_rank(observation, category=existing_category, contrast=0.2, group=kept_group)
        message = _result_message(team_id=self.team.id, observation_id=str(observation.id), scanner_id=str(scanner.id))
        if outcome == "missing":
            observation.delete()

        with (
            patch(
                f"{_HIGHLIGHT_RANK}.classification.anchor_vectors",
                AsyncMock(side_effect=anchor_error, return_value=self._ANCHORS),
            ),
            patch(f"{_CONSUMER}._RETRY_WINDOW_S", 0),
            patch(f"{_CONSUMER}._ERROR_RETRY_WINDOW_S", 0),
            # It would close the connection that holds the test transaction.
            patch(f"{_CONSUMER}.close_old_connections"),
        ):
            assert async_to_sync(HighlightRankConsumer(MagicMock()).handle)(message, math.inf) == outcome

        if outcome == "missing":
            return
        rank = ReplayObservationRank.objects.for_team(self.team.id).filter(observation_id=observation.id).first()
        if expected_category is None:
            assert rank is None
            return
        assert rank is not None
        assert rank.category == expected_category
        assert rank.feed_group_id is not None and (rank.feed_group_id == kept_group) == existing_group
        took_centre = ReplayScannerSemanticCenter.objects.for_team(self.team.id).filter(scanner_id=scanner.id).exists()
        assert took_centre is not existing_group

    @parameterized.expand(
        [
            # A revoked partition stops the batch, and the rest of it is read again rather than skipped.
            ("revoked_partition", KafkaException("partition revoked"), "ranked", [0], 1),
            # A message still failing at the end of the batch budget goes back to Kafka unstored.
            ("deferred_retry", None, "deferred", [], 0),
        ]
    )
    def test_unfinished_messages_are_read_again(
        self, _name: str, store_error: Exception | None, outcome: str, stored: list[int], rewind_from: int
    ) -> None:
        messages = [
            MagicMock(
                **{
                    "error.return_value": None,
                    "timestamp.return_value": (1, 0),
                    "value.return_value": _result_message(observation_id=str(uuid.uuid4())),
                    "topic.return_value": "results",
                    "partition.return_value": 0,
                    "offset.return_value": offset,
                }
            )
            for offset in range(3)
        ]
        consumer = MagicMock(**{"store_offsets.side_effect": store_error})

        with (
            patch.object(HighlightRankConsumer, "_rank_together", AsyncMock(return_value=None)),
            patch.object(HighlightRankConsumer, "_handle_request", AsyncMock(return_value=outcome)),
            patch(f"{_CONSUMER}.close_old_connections"),
        ):
            async_to_sync(HighlightRankConsumer(MagicMock()).process_batch)(consumer, messages)

        assert [c.kwargs["message"] for c in consumer.store_offsets.call_args_list] == [messages[i] for i in stored]
        (seek,) = consumer.seek.call_args_list
        assert seek.args[0].offset == rewind_from

    def _scanner(self, name: str, team: Team | None = None) -> ReplayScanner:
        return ReplayScanner.objects.create(
            team=team or self.team,
            name=name,
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )

    def _kafka_messages(self, observations: list[ReplayObservation]) -> list[MagicMock]:
        return [
            MagicMock(
                **{
                    "error.return_value": None,
                    "value.return_value": _result_message(
                        team_id=observation.team_id,
                        observation_id=str(observation.id),
                        scanner_id=str(observation.scanner_id),
                        vector=[1.0, 0.1 * (offset % 3), 0.05 * offset],
                    ),
                    "topic.return_value": "results",
                    "partition.return_value": 0,
                    "offset.return_value": offset,
                }
            )
            for offset, observation in enumerate(observations)
        ]

    def _process(self, messages: list[MagicMock]) -> MagicMock:
        kafka = MagicMock()
        with (
            patch(f"{_HIGHLIGHT_RANK}.classification.anchor_vectors", AsyncMock(return_value=self._ANCHORS)),
            patch(f"{_CONSUMER}.close_old_connections"),
            patch(f"{_CONSUMER}.name_theme", AsyncMock(return_value=None)),
        ):
            async_to_sync(HighlightRankConsumer(MagicMock()).process_batch)(kafka, messages)
        return kafka

    def test_a_batch_costs_a_bounded_number_of_statements(self) -> None:
        other_team = Team.objects.create(organization=self.organization, project=self.team.project)
        busy, quiet, elsewhere = self._scanner("busy"), self._scanner("quiet"), self._scanner("elsewhere", other_team)
        observations = [
            *(self._observation(busy, f"sess-{i}") for i in range(6)),
            self._observation(quiet, "sess-quiet"),
            self._observation(elsewhere, "sess-elsewhere"),
        ]
        feed_group_cache.clear()

        with CaptureQueriesContext(connection) as queries:
            kafka = self._process(self._kafka_messages(observations))

        assert kafka.store_offsets.call_count == len(observations)
        grouped = ReplayObservationRank.objects.unscoped().filter(feed_group_id__isnull=False).count()
        assert grouped == len(observations)
        assert len(queries) <= 60
        changes = ReplayHighlightFeedState.objects.unscoped().values_list("team_id", "changes")
        assert sorted(changes) == sorted([(self.team.id, 1), (other_team.id, 1)])

    def test_a_poison_message_fails_alone_and_the_rest_of_its_team_still_ranks(self) -> None:
        scanner = self._scanner("busy")
        observations = [self._observation(scanner, f"sess-{i}") for i in range(3)]
        messages = self._kafka_messages(observations)
        # The anchors are three-dimensional, so a two-dimensional vector fails to classify.
        messages[1].value.return_value = _result_message(
            team_id=self.team.id, observation_id=str(observations[1].id), scanner_id=str(scanner.id), vector=[1.0, 0.2]
        )

        with patch(f"{_CONSUMER}._ERROR_RETRY_WINDOW_S", 0):
            kafka = self._process(messages)

        assert kafka.store_offsets.call_count == len(observations)
        grouped = ReplayObservationRank.objects.for_team(self.team.id).filter(feed_group_id__isnull=False)
        assert set(grouped.values_list("observation_id", flat=True)) == {observations[0].id, observations[2].id}

    def test_a_scanner_that_fails_inside_a_team_rolls_back_the_whole_team(self) -> None:
        good_scanner, bad_scanner = self._scanner("good"), self._scanner("bad")
        good = [self._observation(good_scanner, f"sess-{i}") for i in range(2)]
        bad = self._observation(bad_scanner, "sess-bad")
        feed_group_cache.clear()
        real_assign = assign_semantics_batch

        def assign(*, team_id: int, scanner_id: str, items: Any) -> Any:
            assigned = real_assign(team_id=team_id, scanner_id=scanner_id, items=items)
            if scanner_id == str(bad_scanner.id):
                raise RuntimeError("theme table locked")
            return assigned

        with (
            patch(f"{_CONSUMER}.assign_semantics_batch", side_effect=assign),
            patch(f"{_CONSUMER}._ERROR_RETRY_WINDOW_S", 0),
        ):
            kafka = self._process(self._kafka_messages([*good, bad]))

        assert kafka.store_offsets.call_count == 3
        ranks = ReplayObservationRank.objects.for_team(self.team.id)
        assert set(ranks.values_list("observation_id", flat=True)) == {o.id for o in good}
        groups = ReplayScannerFeedGroup.objects.for_team(self.team.id).filter(scanner_id=good_scanner.id)
        assert sum(groups.values_list("member_count", flat=True)) == len(good)

    def test_a_result_joins_its_observations_stored_scanner_not_the_one_it_names(self) -> None:
        owner, other = self._scanner("owner"), self._scanner("other")
        observation = self._observation(owner, "sess-0")
        message = _result_message(team_id=self.team.id, observation_id=str(observation.id), scanner_id=str(other.id))
        messages = self._kafka_messages([observation])
        messages[0].value.return_value = message

        self._process(messages)

        centres = ReplayScannerSemanticCenter.objects.for_team(self.team.id)
        assert list(centres.values_list("scanner_id", "member_count")) == [(owner.id, 1)]

    def test_a_failing_team_retries_in_poll_order_behind_other_teams(self) -> None:
        other_team = Team.objects.create(organization=self.organization, project=self.team.project)
        observations = [
            self._observation(self._scanner("a"), "sess-a0"),
            self._observation(self._scanner("b", other_team), "sess-b1"),
            self._observation(self._scanner("a2"), "sess-a2"),
        ]
        messages = self._kafka_messages(observations)
        kafka = MagicMock()

        last = str(observations[2].id)

        async def handle_request(request: RankRequest, _deadline: float) -> str:
            return "deferred" if request.observation_id == last else "ranked"

        with (
            patch.object(HighlightRankConsumer, "_rank_together", AsyncMock(return_value=None)),
            patch.object(HighlightRankConsumer, "_handle_request", side_effect=handle_request),
            patch(f"{_CONSUMER}.close_old_connections"),
        ):
            async_to_sync(HighlightRankConsumer(MagicMock()).process_batch)(kafka, messages)

        assert [c.kwargs["message"] for c in kafka.store_offsets.call_args_list] == messages[:2]
        (seek,) = kafka.seek.call_args_list
        assert seek.args[0].offset == 2

    def test_a_deferred_failure_keeps_its_retry_window_in_the_next_batch(self) -> None:
        consumer = HighlightRankConsumer(MagicMock())
        message = _result_message()

        with (
            patch.object(HighlightRankConsumer, "_rank_team", AsyncMock(side_effect=RuntimeError("postgres down"))),
            patch(f"{_CONSUMER}.close_old_connections"),
        ):
            for _ in range(2):
                assert async_to_sync(consumer.handle)(message, time.monotonic()) == "deferred"


class TestHighlightRankConsumerRetries(SimpleTestCase):
    @parameterized.expand(
        [
            # The database being away waits out the full window, so a short outage costs no ranks.
            ("database_error_keeps_retrying", OperationalError("server closed the connection"), "deferred"),
            # Any other error holds every partition behind it, so it gives up after the short window.
            ("other_error_gives_up_sooner", ValueError("bad vector"), "failed"),
        ]
    )
    def test_a_failure_gives_up_after_the_window_for_its_kind(self, _name: str, error: Exception, outcome: str) -> None:
        consumer = HighlightRankConsumer(MagicMock())
        consumer._first_failed_at["obs-1"] = time.monotonic() - 90

        with (
            patch.object(HighlightRankConsumer, "_rank_team", AsyncMock(side_effect=error)),
            patch(f"{_CONSUMER}.close_old_connections"),
        ):
            assert async_to_sync(consumer.handle)(_result_message(), time.monotonic()) == outcome

    def test_a_hung_naming_call_counts_a_timeout(self) -> None:
        async def never_returns(*_args: Any) -> None:
            await asyncio.Event().wait()

        def timeouts() -> float:
            labels = {"outcome": "timeout"}
            return REGISTRY.get_sample_value("replay_vision_highlight_rank_consumer_theme_naming_total", labels) or 0.0

        before = timeouts()
        with (
            patch(f"{_CONSUMER}.name_theme", never_returns),
            patch(f"{_CONSUMER}._NAMING_TIMEOUT_S", 0.01),
        ):
            async_to_sync(HighlightRankConsumer._name)(7, uuid.uuid4(), timezone.now())

        assert timeouts() == before + 1
