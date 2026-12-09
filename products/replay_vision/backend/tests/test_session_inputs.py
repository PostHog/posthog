import json
import time
import uuid
import asyncio
import datetime as dt
import contextlib
from typing import Any

import pytest
import time_machine
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.test import override_settings

from asgiref.sync import sync_to_async
from temporalio.exceptions import ApplicationError

from posthog.redis import get_async_client

from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend.temporal.activities.ensure_session_asset import ensure_session_asset
from products.replay_vision.backend.temporal.activities.fetch_session_events import (
    _process_events,
    fetch_session_events,
)
from products.replay_vision.backend.temporal.activities.fetch_session_network import fetch_session_network
from products.replay_vision.backend.temporal.errors import INELIGIBLE_SESSION_ERROR_TYPE, IneligibleSessionError
from products.replay_vision.backend.temporal.network_capture import SessionNetworkPayload
from products.replay_vision.backend.temporal.state import (
    StateActivitiesEnum,
    generate_state_key,
    get_data_class_from_redis,
    store_data_in_redis,
)
from products.replay_vision.backend.temporal.types import (
    EnsureSessionAssetInputs,
    EnsureSessionAssetOutput,
    EventTable,
    FetchSessionEventsInputs,
    FetchSessionNetworkInputs,
    ScannerLlmInputs,
    SessionMetadata,
)
from products.replay_vision.backend.tests.helpers import _make_observation, make_scanner
from products.session_replay.backend.facade import api as session_replay_api
from products.session_replay.backend.facade.contracts import (
    RecordingBlock,
    RecordingDeletedError,
    ReplayMetadata,
    SessionEventsPage,
)


@pytest.mark.django_db(transaction=True)
class TestFetchSessionEventsActivity:
    def _mock_session_replay_api(
        self,
        metadata: dict | None,
        pages: list[tuple],
    ) -> MagicMock:
        """Pages may be 2-tuples (columns, rows) or 3-tuples (columns, rows, has_more); has_more defaults to False."""
        normalized = [
            SessionEventsPage(columns=page[0], rows=page[1], has_more=page[2] if len(page) == 3 else False)
            for page in pages
        ]
        mock_obj = MagicMock(spec=session_replay_api)
        mock_obj.recording_metadata.return_value = ReplayMetadata(**metadata) if metadata is not None else None
        mock_obj.recording_events_page.side_effect = normalized
        return mock_obj

    @pytest.mark.asyncio
    async def test_stashes_scanner_llm_inputs_in_redis(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        end = dt.datetime(2026, 5, 12, 10, 5, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": end, "duration": 300, "active_seconds": 200}

        mock_obj = self._mock_session_replay_api(
            metadata,
            [(["event", "timestamp", "$session_id"], [("$pageview", start, "sess-1")])],
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(
                    observation_id=observation_id,
                    team_id=scanner.team_id,
                    session_id="sess-1",
                )
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        assert stored.session_id == "sess-1"
        assert stored.team_id == scanner.team_id
        assert stored.events.columns == ["event_uuid", "event", "timestamp", "$session_id"]
        assert stored.metadata.start_time == start
        assert stored.metadata.end_time == end
        assert stored.metadata.duration_seconds == 300.0
        assert len(stored.events.rows) == 1
        assert stored.events.rows[0][1:] == ["$pageview", "2026-05-12T10:00:00Z", "sess-1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stale_attempt", [False, True])
    async def test_resolved_identity_reaches_both_the_payload_and_the_observation_row(
        self, stale_attempt: bool
    ) -> None:
        # The row's `recording_subject_email` and the prompt's identity block are fed by one resolution step.
        # If it stops populating, the email silently goes NULL — breaking the pinned properties, the
        # `recording_subject` filter, and the `order_by` — while every scan still succeeds.
        scanner = await sync_to_async(make_scanner)()
        observation = await sync_to_async(_make_observation)(scanner)
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        end = dt.datetime(2026, 5, 12, 10, 5, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": end, "duration": 300, "active_seconds": 200}
        mock_obj = self._mock_session_replay_api(
            metadata,
            [(["event", "timestamp", "$session_id"], [("$pageview", start, "sess-1")])],
        )

        with (
            patch(
                "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
                mock_obj,
            ),
            patch(
                "products.replay_vision.backend.temporal.activities.fetch_session_events.fetch_session_person_properties",
                return_value={
                    "email": "rene@customer.example",
                    "name": "Rene Diaz",
                    "org__name": "Customer Co",
                    "$geoip_country_code": "US",
                    "$geoip_subdivision_1_code": "CA",
                },
            ),
        ):
            # A fetch from an attempt a retry has since replaced must leave the retry's row alone.
            attempt = observation.created_at - dt.timedelta(minutes=1) if stale_attempt else observation.created_at
            await fetch_session_events(
                FetchSessionEventsInputs(
                    observation_id=observation.id,
                    team_id=scanner.team_id,
                    session_id="sess-1",
                    attempt_created_at=attempt,
                )
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation.id))
        await sync_to_async(observation.refresh_from_db)()
        if stale_attempt:
            # The Redis key is shared by every attempt, so the stale payload must not reach the retry's model call.
            assert not await redis_client.exists(key)
            assert observation.recording_subject_email is None
            return
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        assert stored.identity.person_email == "rene@customer.example"
        assert stored.identity.person_name == "Rene Diaz"
        assert stored.identity.person_organization == "Customer Co"
        assert stored.session_geoip == {"$geoip_country_code": "US", "$geoip_subdivision_1_code": "CA"}

        assert observation.recording_subject_email == "rene@customer.example"
        assert observation.session_geoip == {"$geoip_country_code": "US", "$geoip_subdivision_1_code": "CA"}

    @pytest.mark.asyncio
    async def test_is_idempotent_when_redis_already_has_payload(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        # Pre-populate Redis as if a previous run had finished.
        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        existing = ScannerLlmInputs(
            session_id="sess-1",
            team_id=scanner.team_id,
            events=EventTable(columns=["event"], rows=[["$pageview"]]),
            metadata=SessionMetadata(
                start_time=dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC),
                end_time=dt.datetime(2026, 5, 12, 10, 5, 0, tzinfo=dt.UTC),
                duration_seconds=300.0,
            ),
        )
        await store_data_in_redis(redis_client, key, existing.model_dump_json())

        mock_obj = MagicMock(spec=session_replay_api)
        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(
                    observation_id=observation_id,
                    team_id=scanner.team_id,
                    session_id="sess-1",
                )
            )

        mock_obj.recording_metadata.assert_not_called()
        mock_obj.recording_events_page.assert_not_called()

    @pytest.mark.parametrize(
        "metadata,expected_kind,expected_substring",
        [
            (None, "no_recording", "No replay metadata"),
            (
                {
                    "start_time": dt.datetime(2026, 5, 12, tzinfo=dt.UTC),
                    "end_time": dt.datetime(2026, 5, 12, 0, 0, 5, tzinfo=dt.UTC),
                    "duration": 5,  # under 15s floor
                    "active_seconds": 5,
                },
                "too_short",
                "Only 5",
            ),
            (
                {
                    "start_time": dt.datetime(2026, 5, 12, tzinfo=dt.UTC),
                    "end_time": dt.datetime(2026, 5, 12, 0, 5, tzinfo=dt.UTC),
                    "duration": 300,
                    "active_seconds": 3,  # under 10s floor
                },
                "too_inactive",
                "Only 3s of active",
            ),
            (
                {
                    "start_time": dt.datetime(2026, 5, 12, tzinfo=dt.UTC),
                    "end_time": dt.datetime(2026, 5, 12, 2, tzinfo=dt.UTC),
                    "duration": 7200,
                    "active_seconds": 5000,  # over 3600 cap
                },
                "too_long",
                "5000s of active",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_raises_ineligible_session_error_with_kind(
        self, metadata: dict | None, expected_kind: str, expected_substring: str
    ) -> None:
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        mock_obj = self._mock_session_replay_api(metadata, [(["event"], [("$pageview",)])])

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            with pytest.raises(IneligibleSessionError) as exc_info:
                await fetch_session_events(
                    FetchSessionEventsInputs(
                        observation_id=observation_id, team_id=scanner.team_id, session_id="sess-x"
                    )
                )

        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == INELIGIBLE_SESSION_ERROR_TYPE
        assert exc_info.value.kind == expected_kind
        # Kind is also in `details[0]` so the workflow can read it off the wire-serialized ApplicationError.
        assert exc_info.value.details == (expected_kind,)
        assert expected_substring in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_raises_ineligible_no_events_when_session_returns_empty_pages(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        metadata = {
            "start_time": dt.datetime(2026, 5, 12, tzinfo=dt.UTC),
            "end_time": dt.datetime(2026, 5, 12, 0, 5, tzinfo=dt.UTC),
            "duration": 300,
            "active_seconds": 200,
        }
        # Empty columns + no rows triggers `fetch_session_payload` to return None.
        mock_obj = self._mock_session_replay_api(metadata, [([], [])])

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            with pytest.raises(IneligibleSessionError) as exc_info:
                await fetch_session_events(
                    FetchSessionEventsInputs(
                        observation_id=observation_id, team_id=scanner.team_id, session_id="sess-empty"
                    )
                )

        assert exc_info.value.non_retryable is True
        assert exc_info.value.kind == "no_events"
        assert exc_info.value.details == ("no_events",)

    @pytest.mark.asyncio
    async def test_requests_extra_fields_and_event_blocklist(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": start, "duration": 60, "active_seconds": 30}
        mock_obj = self._mock_session_replay_api(metadata, [(["event"], [("$pageview",)])])

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(observation_id=observation_id, team_id=scanner.team_id, session_id="sess-1")
            )

        kwargs = mock_obj.recording_events_page.call_args_list[0].kwargs
        # A first page other than 0 would silently skip the session's first events.
        assert kwargs["page"] == 0
        assert kwargs["limit"] == 2000
        assert kwargs["events_to_ignore"] == ["$feature_flag_called"]
        assert "elements_chain_ids" in kwargs["extra_fields"]
        assert "properties.$exception_types" in kwargs["extra_fields"]
        assert "properties.$exception_values" in kwargs["extra_fields"]

    @pytest.mark.asyncio
    async def test_simplifies_repeated_urls_and_window_ids(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": start, "duration": 60, "active_seconds": 30}
        long_url = "https://app.example.com/very/long/path?with=querystring&that=repeats"
        win = "01931abc-1234-7890-abcd-ef0123456789"
        mock_obj = self._mock_session_replay_api(
            metadata,
            [
                (
                    ["event", "$current_url", "$window_id"],
                    [
                        ("$pageview", long_url, win),
                        ("button_click", long_url, win),
                        ("$pageview", long_url + "/sub", win),
                    ],
                )
            ],
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(observation_id=observation_id, team_id=scanner.team_id, session_id="sess-1")
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        # 2 unique URLs, 1 unique window — mappings are reverse (short -> actual).
        assert stored.url_mapping == {"url_1": long_url, "url_2": long_url + "/sub"}
        assert stored.window_mapping == {"window_1": win}
        # Row values for $current_url and $window_id are now the short tokens.
        url_col = stored.events.columns.index("$current_url")
        window_col = stored.events.columns.index("$window_id")
        assert [row[url_col] for row in stored.events.rows] == ["url_1", "url_1", "url_2"]
        assert {row[window_col] for row in stored.events.rows} == {"window_1"}

    @pytest.mark.asyncio
    async def test_deduplicates_identical_content_despite_distinct_uuids(self) -> None:
        # `uuid` is fetched per event but excluded from the dedup hash — otherwise identical events never collapse.
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": start, "duration": 60, "active_seconds": 30}
        mock_obj = self._mock_session_replay_api(
            metadata,
            [
                (
                    ["event", "timestamp", "uuid"],
                    [
                        ("rageclick", start, "00000000-0000-0000-0000-000000000001"),
                        ("rageclick", start, "00000000-0000-0000-0000-000000000002"),  # distinct uuid, same content
                        ("rageclick", start, "00000000-0000-0000-0000-000000000003"),
                        ("$pageview", start, "00000000-0000-0000-0000-000000000004"),
                    ],
                )
            ],
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(observation_id=observation_id, team_id=scanner.team_id, session_id="sess-1")
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        assert len(stored.events.rows) == 2  # rageclick collapsed, $pageview kept
        assert "event_uuid" in stored.events.columns
        assert "uuid" not in stored.events.columns
        assert set(stored.event_timestamps.keys()) == {
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000004",
        }

    @pytest.mark.asyncio
    async def test_session_metadata_round_trips_to_payload(self) -> None:
        # `ReplayMetadata` uses `first_url` (not `start_url`) and has no `inactive_seconds` — we derive it from duration.
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        metadata = {
            "start_time": start,
            "end_time": start,
            "duration": 240,
            "active_seconds": 180,
            "click_count": 23,
            "keypress_count": 41,
            "mouse_activity_count": 156,
            "first_url": "https://app.example.com/dashboard",
            "console_error_count": 3,
        }
        mock_obj = self._mock_session_replay_api(metadata, [(["event"], [("$pageview",)])])

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(observation_id=observation_id, team_id=scanner.team_id, session_id="sess-1")
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        m = stored.metadata
        assert m.active_seconds == 180
        assert m.inactive_seconds == 60  # derived: duration (240) − active (180)
        assert m.click_count == 23
        assert m.start_url == "https://app.example.com/dashboard"
        assert m.console_error_count == 3

    @pytest.mark.asyncio
    async def test_loads_every_page_until_source_is_exhausted(self) -> None:
        # Below the row cap, a page reporting `has_more` keeps paging and loads the whole session.
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": start, "duration": 60, "active_seconds": 30}
        cols = ["event", "timestamp", "$session_id"]
        mock_obj = self._mock_session_replay_api(
            metadata,
            [
                (cols, [("$pageview", start, "a"), ("$autocapture", start, "b")], True),
                (cols, [("$click", start, "c")], False),
            ],
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
            mock_obj,
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(observation_id=observation_id, team_id=scanner.team_id, session_id="sess-1")
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        assert mock_obj.recording_events_page.call_count == 2  # paged through both, not capped at one page
        assert len(stored.events.rows) == 3  # every event from both pages
        assert stored.events_truncated is False

    @pytest.mark.asyncio
    async def test_stops_paging_at_the_row_cap_and_marks_the_result_truncated(self) -> None:
        # Eligibility caps active seconds, not event count, so an instrumentation loop can page forever
        # and blow up worker memory, the Redis blob, and the events index. The prompt has to say so, or
        # the model reads a missing late event as "nothing happened".
        scanner = await sync_to_async(make_scanner)()
        observation_id = uuid.uuid4()
        start = dt.datetime(2026, 5, 12, 10, 0, 0, tzinfo=dt.UTC)
        metadata = {"start_time": start, "end_time": start, "duration": 60, "active_seconds": 30}
        cols = ["event", "timestamp", "$session_id"]

        # Distinct per page: the cap counts raw rows, before `_process_events` dedups them.
        def _page(offset: int) -> list[tuple]:
            return [("$autocapture", start, f"s-{offset + i}") for i in range(4)]

        mock_obj = self._mock_session_replay_api(
            metadata, [(cols, _page(0), True), (cols, _page(4), True), (cols, _page(8), True)]
        )

        with (
            patch(
                "products.replay_vision.backend.temporal.activities.fetch_session_events.session_replay_api",
                mock_obj,
            ),
            patch("products.replay_vision.backend.temporal.activities.fetch_session_events._MAX_TOTAL_EVENT_ROWS", 6),
        ):
            await fetch_session_events(
                FetchSessionEventsInputs(observation_id=observation_id, team_id=scanner.team_id, session_id="sess-1")
            )

        redis_client = get_async_client(settings.REPLAY_VISION_REDIS_URL)
        key = generate_state_key(label=StateActivitiesEnum.SESSION_EVENTS, state_id=str(observation_id))
        stored = await get_data_class_from_redis(redis_client, key, target_class=ScannerLlmInputs)
        assert stored is not None
        # Two pages of 4 reach 8 rows, past the cap of 6: it stops there rather than draining the source.
        assert mock_obj.recording_events_page.call_count == 2
        assert len(stored.events.rows) == 6
        assert stored.events_truncated is True


class TestFetchSessionNetworkActivity:
    @pytest.mark.asyncio
    async def test_unconfigured_recording_api_fails_without_retry(self) -> None:
        with override_settings(RECORDING_API_URL=""):
            with pytest.raises(ApplicationError) as exc_info:
                await fetch_session_network(
                    FetchSessionNetworkInputs(observation_id=uuid.uuid4(), team_id=1, session_id="sess-1")
                )

        assert exc_info.value.non_retryable is True
        assert "RECORDING_API_URL" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_a_long_block_listing_is_read_not_refused(self) -> None:
        # A block count gate refused the median recording: real sessions run to hundreds of blocks. Only
        # the compressed size refuses a session now, and the read itself is bounded by its own deadline.
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        blocks = [
            RecordingBlock(key=f"k{i}", start_byte=0, end_byte=1024, start_timestamp="", end_timestamp="")
            for i in range(700)
        ]
        with (
            patch.object(mod, "list_recording_blocks", AsyncMock(return_value=blocks)),
            patch.object(mod, "_collect", AsyncMock(return_value=SessionNetworkPayload(captured=True))) as collect,
        ):
            payload = await mod._load_payload(team_id=1, session_id="sess-1")

        assert collect.await_count == 1, "a 700-block listing must still be read"
        assert payload.captured is True

    @pytest.mark.asyncio
    async def test_a_stalled_block_cannot_outlive_the_read_budget(self) -> None:
        # A request carries its own 30s timeout, so a deadline checked only between batches lets the read
        # run far past its budget and can spend the activity's whole timeout before anything is stored.
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        blocks = [
            RecordingBlock(key=f"k{i}", start_byte=0, end_byte=16, start_timestamp="", end_timestamp="")
            for i in range(8)
        ]

        class _StalledClient:
            async def fetch_block(self, *args: Any, **kwargs: Any) -> bytes:
                await asyncio.Event().wait()
                return b""

        @contextlib.asynccontextmanager
        async def _client(*args: Any, **kwargs: Any) -> Any:
            yield _StalledClient()

        started = time.monotonic()
        with (
            patch.object(mod, "recording_block_reader", _client),
            patch.object(mod, "_READ_BUDGET_SECONDS", 0.2),
        ):
            payload = await mod._collect(blocks, session_id="sess-1", team_id=1)
        elapsed = time.monotonic() - started

        assert elapsed < 5, f"the read ran {elapsed:.1f}s past a 0.2s budget"
        assert payload.partial is True
        assert payload.captured is False

    @pytest.mark.asyncio
    async def test_a_cancelled_read_stops_its_fetches_before_the_reader_closes(self) -> None:
        # Prepare cancels the network read once the session is ineligible, and a fetch still running after
        # the reader's session closes fails with "Connector is closed.".
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        blocks = [
            RecordingBlock(key=f"k{i}", start_byte=0, end_byte=16, start_timestamp="", end_timestamp="")
            for i in range(2)
        ]
        events: list[str] = []
        all_started = asyncio.Event()
        started = 0

        class _StalledClient:
            async def fetch_block(self, *args: Any, **kwargs: Any) -> bytes:
                nonlocal started
                started += 1
                if started == len(blocks):
                    all_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    events.append("fetch_cancelled")
                    raise
                return b""

        @contextlib.asynccontextmanager
        async def _client(*args: Any, **kwargs: Any) -> Any:
            try:
                yield _StalledClient()
            finally:
                events.append("reader_closed")

        with patch.object(mod, "recording_block_reader", _client):
            read = asyncio.create_task(mod._collect(blocks, session_id="sess-1", team_id=1))
            await asyncio.wait_for(all_started.wait(), timeout=5)
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read

        assert events == ["fetch_cancelled", "fetch_cancelled", "reader_closed"]

    @pytest.mark.asyncio
    async def test_a_stalled_block_does_not_discard_its_finished_siblings(self) -> None:
        # Cancelling the batch on timeout must not throw away the blocks that already came back: those
        # requests are the partial result the scan is promised.
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        fast = json.dumps(
            {
                "window_id": "w1",
                "data": [
                    {
                        "type": 6,
                        "timestamp": 1000,
                        "data": {
                            "plugin": "rrweb/network@1",
                            "payload": {"requests": [{"name": "https://app.test/boom", "status": 500}]},
                        },
                    }
                ],
            }
        ).encode()

        class _OneFastOneStalled:
            def __init__(self) -> None:
                self.served = 0

            async def fetch_block(self, key: str, *args: Any, **kwargs: Any) -> bytes:
                if key == "fast":
                    self.served += 1
                    return fast
                await asyncio.Event().wait()
                return b""

        @contextlib.asynccontextmanager
        async def _client(*args: Any, **kwargs: Any) -> Any:
            yield _OneFastOneStalled()

        blocks = [
            RecordingBlock(key="fast", start_byte=0, end_byte=16, start_timestamp="", end_timestamp=""),
            RecordingBlock(key="stalled", start_byte=0, end_byte=16, start_timestamp="", end_timestamp=""),
        ]
        with (
            patch.object(mod, "recording_block_reader", _client),
            patch.object(mod, "_READ_BUDGET_SECONDS", 0.3),
        ):
            payload = await mod._collect(blocks, session_id="sess-1", team_id=1)

        assert payload.partial is True
        assert [r.url for r in payload.requests] == ["https://app.test/boom"], "the finished block was lost"

    @pytest.mark.asyncio
    async def test_a_separator_inside_a_compressed_payload_does_not_split_its_line(self) -> None:
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        snapshot = {"type": 2, "timestamp": 900, "data": "gzip\x1ebytes\u2028here"}
        failure = {
            "type": 6,
            "timestamp": 1000,
            "data": {
                "plugin": "rrweb/network@1",
                "payload": {"requests": [{"name": "https://app.test/boom", "status": 500}]},
            },
        }
        content = json.dumps({"window_id": "w1", "data": [snapshot, failure]}, ensure_ascii=False).encode()

        class _Client:
            async def fetch_block(self, *args: Any, **kwargs: Any) -> bytes:
                return content

        @contextlib.asynccontextmanager
        async def _client(*args: Any, **kwargs: Any) -> Any:
            yield _Client()

        blocks = [RecordingBlock(key="k", start_byte=0, end_byte=16, start_timestamp="", end_timestamp="")]
        with patch.object(mod, "recording_block_reader", _client):
            payload = await mod._collect(blocks, session_id="sess-1", team_id=1)

        assert [r.url for r in payload.requests] == ["https://app.test/boom"]

    def test_a_batch_is_bounded_by_bytes_not_only_by_count(self) -> None:
        # Concurrency alone does not bound memory: blocks reach tens of MiB, and four decompressed at
        # once would threaten the worker's limit.
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        def block(size: int) -> RecordingBlock:
            return RecordingBlock(key="k", start_byte=0, end_byte=size, start_timestamp="", end_timestamp="")

        small = [block(1024) for _ in range(8)]
        assert len(mod._next_batch(small, 0)) == mod._BLOCK_CONCURRENCY

        large = [block(mod._MAX_BATCH_COMPRESSED_BYTES) for _ in range(4)]
        assert len(mod._next_batch(large, 0)) == 1, "one oversized block must not ride with three others"

        # A block bigger than the whole budget still gets read, on its own.
        assert len(mod._next_batch([block(mod._MAX_BATCH_COMPRESSED_BYTES * 4)], 0)) == 1

    @pytest.mark.asyncio
    async def test_a_deleted_recording_reads_as_no_network_data(self) -> None:
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        with (
            patch.object(mod, "list_recording_blocks", AsyncMock(side_effect=RecordingDeletedError("deleted"))),
            patch.object(mod, "_collect", AsyncMock()) as collect,
        ):
            payload = await mod._load_payload(team_id=1, session_id="sess-1")

        assert collect.await_count == 0
        assert payload == SessionNetworkPayload()

    @pytest.mark.asyncio
    async def test_a_listing_over_the_size_ceiling_is_refused(self) -> None:
        from products.replay_vision.backend.temporal.activities import fetch_session_network as mod

        huge = [
            RecordingBlock(
                key="k", start_byte=0, end_byte=mod._MAX_COMPRESSED_BYTES + 1, start_timestamp="", end_timestamp=""
            )
        ]
        with (
            patch.object(mod, "list_recording_blocks", AsyncMock(return_value=huge)),
            patch.object(mod, "_collect", AsyncMock()) as collect,
        ):
            payload = await mod._load_payload(team_id=1, session_id="sess-1")

        assert collect.await_count == 0
        # Not "clean": a session never read cannot show that nothing failed.
        assert payload.partial is True
        assert payload.captured is False


@pytest.mark.django_db(transaction=True)
class TestEnsureSessionAssetActivity:
    @pytest.mark.asyncio
    @time_machine.travel("2026-06-15T10:30:00Z", tick=False)
    async def test_creates_new_asset_with_vision_render_params(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        result = await ensure_session_asset(EnsureSessionAssetInputs(team_id=scanner.team_id, session_id="sess-fresh"))
        assert isinstance(result, EnsureSessionAssetOutput)

        asset = await ExportedAsset.objects.aget(pk=result.asset_id)
        assert asset.team_id == scanner.team_id
        assert asset.export_format == "video/mp4"
        assert asset.is_system is True
        ctx = asset.export_context or {}
        assert ctx["session_recording_id"] == "sess-fresh"
        assert ctx["playback_speed"] == 8
        assert ctx["recording_fps"] == 3
        assert ctx["show_metadata_footer"] is True
        # No local override: the expiry has to stay whatever the bucket's lifecycle rule drops at.
        assert asset.expires_after == dt.datetime(2026, 7, 16, tzinfo=dt.UTC)

    @pytest.mark.asyncio
    async def test_reuses_existing_system_asset_for_same_session(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        first = await ensure_session_asset(EnsureSessionAssetInputs(team_id=scanner.team_id, session_id="sess-reuse"))
        second = await ensure_session_asset(EnsureSessionAssetInputs(team_id=scanner.team_id, session_id="sess-reuse"))
        assert first.asset_id == second.asset_id

        @sync_to_async
        def _count() -> int:
            return ExportedAsset.objects.filter(
                team_id=scanner.team_id, export_context__session_recording_id="sess-reuse"
            ).count()

        assert await _count() == 1

    @pytest.mark.asyncio
    async def test_reuse_does_not_mutate_existing_asset(self) -> None:
        scanner = await sync_to_async(make_scanner)()
        first = await ensure_session_asset(
            EnsureSessionAssetInputs(team_id=scanner.team_id, session_id="sess-immutable")
        )

        # Simulate a previous rasterize run writing output fields onto the asset.
        @sync_to_async
        def _stamp_output() -> None:
            asset = ExportedAsset.objects.get(pk=first.asset_id)
            ctx = dict(asset.export_context or {})
            ctx["render_fingerprint"] = "abcdef"
            ctx["content_location"] = "s3://prior/video.mp4"
            asset.export_context = ctx
            asset.save(update_fields=["export_context"])

        await _stamp_output()

        await ensure_session_asset(EnsureSessionAssetInputs(team_id=scanner.team_id, session_id="sess-immutable"))

        asset = await ExportedAsset.objects.aget(pk=first.asset_id)
        ctx = asset.export_context or {}
        assert ctx["render_fingerprint"] == "abcdef"
        assert ctx["content_location"] == "s3://prior/video.mp4"


def test_process_events_reads_the_device_type_and_keeps_it_from_the_model() -> None:
    columns = ["uuid", "event", "timestamp", "$device_type"]
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    rows = [
        ["u1", "$pageview", start, None],
        ["u2", "$autocapture", start + dt.timedelta(seconds=1), "Mobile"],
    ]

    processed = _process_events(columns, rows, session_start=start)

    assert processed.device_type == "Mobile"
    assert "$device_type" not in processed.columns
    assert all("Mobile" not in row for row in processed.rows)
