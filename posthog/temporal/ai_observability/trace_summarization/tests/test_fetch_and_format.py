"""Tests for unified fetch_and_format activity."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models.ai_events.test_util import bulk_create_ai_events
from posthog.temporal.ai_observability.trace_summarization.fetch_and_format import (
    _fetch_and_format_trace,
    _fetch_shared_summary_input,
    _format_generation_text_repr,
    fetch_and_format_activity,
)
from posthog.temporal.ai_observability.trace_summarization.models import FetchAndFormatInput
from posthog.temporal.ai_observability.trace_summarization.queries import TraceSize

from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.event_definitions.backend.models import PropertyDefinition


@asynccontextmanager
async def _noop_heartbeater(*args, **kwargs):
    yield


class TestFormatGenerationTextRepr:
    @pytest.mark.parametrize(
        "generation_data,expected_fragments",
        [
            pytest.param(
                {
                    "model": "gpt-4",
                    "provider": "openai",
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "latency": 1.5,
                    "input": [{"role": "user", "content": "Hello"}],
                    "output": [{"role": "assistant", "content": "Hi there!"}],
                },
                [
                    "Model: gpt-4",
                    "Provider: openai",
                    "input=100",
                    "output=50",
                    "Latency: 1.50s",
                    "[user]: Hello",
                    "[assistant]: Hi there!",
                ],
                id="all_fields",
            ),
            pytest.param(
                {"model": "gpt-4"},
                ["Model: gpt-4"],
                id="minimal_fields",
            ),
            pytest.param(
                {"input": "What is 2+2?", "output": "4"},
                ["What is 2+2?", "4"],
                id="string_input_output",
            ),
        ],
    )
    def test_format_generation(self, generation_data, expected_fragments):
        result = _format_generation_text_repr(generation_data)
        for fragment in expected_fragments:
            assert fragment in result

    def test_minimal_fields_excludes_absent(self):
        result = _format_generation_text_repr({"model": "gpt-4"})
        assert "Provider:" not in result
        assert "Tokens:" not in result

    def test_oversized_input_keeps_output_section(self):
        generation_data = {
            "model": "gpt-4",
            "input": "x" * 5000,
            "output": "DISTINCTIVE_OUTPUT_MARKER",
        }

        result = _format_generation_text_repr(generation_data, max_length=1000)

        assert len(result) <= 1000
        assert "--- Output ---" in result
        assert "DISTINCTIVE_OUTPUT_MARKER" in result

    def test_stays_within_budget_while_repairing_surrogates(self):
        generation_data = {
            "model": "gpt-4",
            "input": "\ud83d\ude00" * 1000,
            "output": "short",
        }

        result = _format_generation_text_repr(generation_data, max_length=200)

        assert len(result) <= 200
        assert result.encode("utf-8")

    def test_truncated_input_keeps_head_and_tail(self):
        generation_data = {
            "input": "SYSTEM_PROMPT_HEAD " + "x" * 5000 + " NEWEST_MESSAGE_TAIL",
            "output": "short",
        }

        result = _format_generation_text_repr(generation_data, max_length=1000)

        assert len(result) <= 1000
        assert "SYSTEM_PROMPT_HEAD" in result
        assert "NEWEST_MESSAGE_TAIL" in result
        assert "[truncated]" in result


class TestFetchAndFormatTrace:
    @patch(
        "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.fetch_trace_size",
        return_value=TraceSize(event_count=0, payload_chars=0),
    )
    @patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.llm_trace_to_formatter_format")
    @patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.fetch_trace")
    @patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.Team.objects.get")
    def test_skips_trace_over_event_limit_before_formatting(
        self, _mock_get_team: MagicMock, mock_fetch: MagicMock, mock_format: MagicMock, _mock_size: MagicMock
    ) -> None:
        mock_fetch.return_value = MagicMock(events=[MagicMock(properties={}) for _ in range(51)])

        result = _fetch_and_format_trace(
            trace_id="oversized-trace",
            team_id=7,
            window_start="2026-04-08T14:00:00+00:00",
            window_end="2026-04-08T15:00:00+00:00",
            max_trace_events=50,
        )

        assert result is not None
        assert result.text_repr is None
        assert result.event_count == 51
        mock_format.assert_not_called()


class TestFetchAndFormatTraceSizePreflight(ClickhouseTestMixin, BaseTest):
    @parameterized.expand([("trace",), ("generation",)])
    def test_shared_summary_omits_member_restricted_input(self, level: str) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        definition = PropertyDefinition.objects.create(
            team=self.team, name="$ai_input", type=PropertyDefinition.Type.EVENT
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=definition,
            access_level="none",
            organization_member=self.organization_membership,
        )
        trace_id, generation_id = str(uuid.uuid4()), str(uuid.uuid4())
        now = datetime.now(UTC)
        bulk_create_ai_events(
            [
                {
                    "event": "$ai_generation",
                    "event_uuid": generation_id,
                    "team": self.team,
                    "distinct_id": "test-user",
                    "timestamp": now,
                    "properties": {
                        "$ai_trace_id": trace_id,
                        "$ai_input": [{"role": "user", "content": "Hidden input"}],
                        "$ai_output": "Visible output",
                    },
                }
            ]
        )
        result = _fetch_shared_summary_input(
            FetchAndFormatInput(
                trace_id=trace_id,
                trace_first_timestamp=now.isoformat(),
                team_id=self.team.pk,
                window_start=(now - timedelta(minutes=5)).isoformat(),
                window_end=(now + timedelta(minutes=5)).isoformat(),
                generation_id=generation_id if level == "generation" else None,
            )
        )
        assert result is not None and result.text_repr is not None
        assert "Visible output" in result.text_repr
        assert "Hidden input" not in result.text_repr

    @parameterized.expand(
        [
            ("heavy_content_outside_window", 5_000, None, True, False),
            ("restricted_heavy_content_outside_window", 5_000, None, True, True),
            ("small_trace", 10, None, False, False),
            ("root_and_duplicate_rows_not_counted", 10, 2, False, False),
            ("over_event_limit", 10, 1, True, False),
        ]
    )
    @patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.fetch_trace", return_value=None)
    def test_skips_oversized_trace_without_loading_it(
        self,
        _name: str,
        old_input_length: int,
        max_trace_events: int | None,
        expect_skip: bool,
        restricted_input: bool,
        mock_fetch: MagicMock,
    ) -> None:
        if restricted_input:
            self.organization.available_product_features = [
                {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
            ]
            self.organization.save()
            definition = PropertyDefinition.objects.create(
                team=self.team, name="$ai_input", type=PropertyDefinition.Type.EVENT
            )
            PropertyAccessControl.objects.create(team=self.team, property_definition=definition, access_level="none")
        trace_id = str(uuid.uuid4())
        window_end = datetime.now(UTC)
        window_start = window_end - timedelta(hours=1)
        recent_generation_uuid = str(uuid.uuid4())
        bulk_create_ai_events(
            [
                {
                    "event": event,
                    "event_uuid": event_uuid,
                    "team": self.team,
                    "distinct_id": "user-1",
                    "timestamp": timestamp,
                    "properties": {"$ai_trace_id": trace_id, "$ai_input": "x" * input_length},
                }
                for event, event_uuid, timestamp, input_length in [
                    ("$ai_trace", None, window_start + timedelta(minutes=1), 5_000),
                    ("$ai_generation", None, window_start - timedelta(days=3), old_input_length),
                    ("$ai_generation", recent_generation_uuid, window_start + timedelta(minutes=5), 10),
                    ("$ai_generation", recent_generation_uuid, window_start + timedelta(minutes=5), 10),
                ]
            ]
        )

        result = _fetch_and_format_trace(
            trace_id=trace_id,
            team_id=self.team.id,
            window_start=window_start.isoformat(),
            window_end=window_end.isoformat(),
            max_raw_trace_size=1_000,
            max_trace_events=max_trace_events,
            bypass_property_access_control=restricted_input,
        )

        if expect_skip:
            assert result is not None
            assert result.text_repr is None
            assert result.event_count == 2
            mock_fetch.assert_not_called()
        else:
            assert result is None
            mock_fetch.assert_called_once()


@patch(
    "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.Heartbeater",
    _noop_heartbeater,
)
class TestFetchAndFormatActivity:
    @pytest.fixture
    def mock_team(self, db):
        from posthog.models.organization import Organization
        from posthog.models.team import Team

        organization = Organization.objects.create(name="Test Org")
        team = Team.objects.create(organization=organization, name="Test Team")
        return team

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_trace_not_found_returns_skipped(self, mock_team):
        with (
            patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.fetch_trace") as mock_fetch,
        ):
            mock_fetch.return_value = None

            result = await fetch_and_format_activity(
                FetchAndFormatInput(
                    trace_id=str(uuid.uuid4()),
                    trace_first_timestamp=datetime.now(UTC).isoformat(),
                    team_id=mock_team.id,
                    window_start="2025-01-01T00:00:00Z",
                    window_end="2025-01-01T01:00:00Z",
                )
            )

            assert result.skipped is True
            assert result.skip_reason == "trace_not_found"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_generation_not_found_returns_skipped(self, mock_team):
        with patch(
            "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.query_ai_events"
        ) as mock_query:
            mock_query.return_value.results = []

            result = await fetch_and_format_activity(
                FetchAndFormatInput(
                    trace_id=str(uuid.uuid4()),
                    trace_first_timestamp=datetime.now(UTC).isoformat(),
                    team_id=mock_team.id,
                    window_start="2025-01-01T00:00:00Z",
                    window_end="2025-01-01T01:00:00Z",
                    generation_id=str(uuid.uuid4()),
                )
            )

            assert result.skipped is True
            assert result.skip_reason == "generation_not_found"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_trace_success_stores_in_redis(self, mock_team):
        from posthog.schema import LLMTrace, LLMTracePerson

        trace_id = str(uuid.uuid4())

        with (
            patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.fetch_trace") as mock_fetch,
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.llm_trace_to_formatter_format"
            ) as mock_to_format,
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.format_trace_text_repr"
            ) as mock_format,
            patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.get_async_client"),
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.store_text_repr"
            ) as mock_store,
        ):
            mock_person = LLMTracePerson(
                uuid=str(uuid.uuid4()), distinct_id="test", created_at=datetime.now(UTC).isoformat(), properties={}
            )
            mock_trace = LLMTrace(
                id=trace_id, createdAt=datetime.now(UTC).isoformat(), distinctId="test", events=[], person=mock_person
            )
            mock_fetch.return_value = mock_trace
            mock_to_format.return_value = ({"id": trace_id}, [{"event": "e1"}, {"event": "e2"}])
            mock_format.return_value = ("L1: text\nL2: more text", False)
            mock_store.return_value = 42

            result = await fetch_and_format_activity(
                FetchAndFormatInput(
                    trace_id=trace_id,
                    trace_first_timestamp=datetime.now(UTC).isoformat(),
                    team_id=mock_team.id,
                    window_start="2025-01-01T00:00:00Z",
                    window_end="2025-01-01T01:00:00Z",
                )
            )

            assert result.skipped is False
            assert result.trace_id == trace_id
            assert result.text_repr_length == len("L1: text\nL2: more text")
            assert result.compressed_size == 42
            assert result.event_count == 2
            assert "trace" in result.redis_key
            mock_store.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_generation_success_stores_in_redis(self, mock_team):
        trace_id = str(uuid.uuid4())
        generation_id = str(uuid.uuid4())

        with (
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.query_ai_events"
            ) as mock_query,
            patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.get_async_client"),
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.store_text_repr"
            ) as mock_store,
        ):
            mock_query.return_value.results = [("gpt-4", "openai", "input text", "output text", 10, 5, 0.5)]
            mock_store.return_value = 30

            result = await fetch_and_format_activity(
                FetchAndFormatInput(
                    trace_id=trace_id,
                    trace_first_timestamp=datetime.now(UTC).isoformat(),
                    team_id=mock_team.id,
                    window_start="2025-01-01T00:00:00Z",
                    window_end="2025-01-01T01:00:00Z",
                    generation_id=generation_id,
                )
            )

            assert result.skipped is False
            assert result.generation_id == generation_id
            assert result.event_count == 1
            assert result.text_repr_length > 0
            assert "generation" in result.redis_key
            mock_store.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_oversized_trace_returns_skipped(self, mock_team):
        from posthog.schema import LLMTrace, LLMTraceEvent, LLMTracePerson

        trace_id = str(uuid.uuid4())

        with (
            patch("posthog.temporal.ai_observability.trace_summarization.fetch_and_format.fetch_trace") as mock_fetch,
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.llm_trace_to_formatter_format"
            ) as mock_to_format,
            patch(
                "posthog.temporal.ai_observability.trace_summarization.fetch_and_format.MAX_TRACE_PROPERTIES_SIZE", 10
            ),
        ):
            mock_person = LLMTracePerson(
                uuid=str(uuid.uuid4()), distinct_id="test", created_at=datetime.now(UTC).isoformat(), properties={}
            )
            big_event = LLMTraceEvent(
                id=str(uuid.uuid4()),
                event="$ai_generation",
                createdAt=datetime.now(UTC).isoformat(),
                properties={"data": "x" * 100},
            )
            mock_trace = LLMTrace(
                id=trace_id,
                createdAt=datetime.now(UTC).isoformat(),
                distinctId="test",
                events=[big_event],
                person=mock_person,
            )
            mock_fetch.return_value = mock_trace
            mock_to_format.return_value = ({}, [{"event": "e1"}])

            result = await fetch_and_format_activity(
                FetchAndFormatInput(
                    trace_id=trace_id,
                    trace_first_timestamp=datetime.now(UTC).isoformat(),
                    team_id=mock_team.id,
                    window_start="2025-01-01T00:00:00Z",
                    window_end="2025-01-01T01:00:00Z",
                )
            )

            assert result.skipped is True
            assert result.skip_reason == "trace_too_large"
            assert result.event_count == 1
