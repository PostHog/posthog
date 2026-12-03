import threading
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import time_machine
from unittest.mock import MagicMock, Mock, patch

import requests
from parameterized import parameterized

from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.sources.metronome.metronome import (
    EPOCH_RFC_3339,
    MetronomeCursorPaginator,
    MetronomeResumeConfig,
    MetronomeWalkStart,
    _clamp_window_start,
    _format_rfc3339,
    _parallel_usage_pages,
    _usage_rows_for_customer,
    _WalkCancelled,
    get_resource,
    metronome_source,
    validate_credentials,
)
from products.warehouse_sources.sources.metronome.settings import (
    INVOICE_BREAKDOWNS_LOOKBACK_SECONDS,
    METRONOME_ENDPOINTS,
    USAGE_DAILY_LOOKBACK_SECONDS,
    USAGE_HOURLY_LOOKBACK_SECONDS,
    usage_history_window,
)
from products.warehouse_sources.sources.metronome.source import MetronomeSource
from products.warehouse_sources.sources.sdk import WorkerShuttingDownError
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    activate_safe_point,
    always,
    scripted_network,
    source_inputs,
)

TRANSPORT = "products.warehouse_sources.sources.metronome.metronome"

# The instant every resolved window in these tests is measured against.
NOW = datetime(2026, 9, 3, 12, 34, 56, tzinfo=UTC)


def _driver(**config_values: Any) -> SourceDriver:
    source = MetronomeSource()
    return SourceDriver(source, source.parse_config({"api_key": "tok", **config_values}))


def _response(body: dict[str, Any]) -> Mock:
    response = Mock()
    response.json.return_value = body
    return response


def _request(params: dict[str, Any] | None = None) -> Mock:
    request = Mock()
    request.params = params if params is not None else {}
    return request


class TestMetronomePaginator:
    def test_stops_on_an_empty_page_that_still_carries_a_cursor(self) -> None:
        # `GET /v1/auditLogs` always returns a cursor, so a cursor-only stop condition would loop
        # forever once the account has no newer entries.
        paginator = MetronomeCursorPaginator()

        paginator.update_state(_response({"data": [], "next_page": "cursor-2"}), data=[])

        assert paginator.has_next_page is False

    def test_time_window_only_rides_the_request_without_a_cursor(self) -> None:
        # Metronome rejects `starting_on` when a cursor is also sent.
        paginator = MetronomeCursorPaginator(first_page_only_params=("starting_on",))
        request = _request({"starting_on": "2026-01-01T00:00:00Z", "sort": "date_asc"})

        paginator.init_request(request)
        assert request.params["starting_on"] == "2026-01-01T00:00:00Z"

        paginator.update_state(_response({"data": [{"id": "a"}], "next_page": "cursor-2"}), data=[{"id": "a"}])
        paginator.update_request(request)

        assert "starting_on" not in request.params
        assert request.params["next_page"] == "cursor-2"
        assert request.params["sort"] == "date_asc"

    def test_resumed_run_drops_the_time_window_from_its_first_request(self) -> None:
        # A resumed run starts mid-pagination, so even its first request carries a cursor.
        paginator = MetronomeCursorPaginator(first_page_only_params=("starting_on",))
        paginator.set_resume_state({"cursor": "cursor-9"})
        request = _request({"starting_on": "2026-01-01T00:00:00Z"})

        paginator.init_request(request)

        assert request.params == {"next_page": "cursor-9"}


class TestMetronomeResources:
    @parameterized.expand(
        [
            ("naive_datetime", datetime(2026, 3, 1, 12, 30, 45, 999999), "2026-03-01T12:30:45Z"),
            ("aware_datetime", datetime(2026, 3, 1, 23, 59, 59, tzinfo=UTC), "2026-03-01T23:59:59Z"),
            ("passthrough_string", "1970-01-01T00:00:00Z", "1970-01-01T00:00:00Z"),
        ]
    )
    def test_format_rfc3339(self, _name, value, expected) -> None:
        assert _format_rfc3339(value) == expected

    def test_audit_logs_incremental_resource_uses_starting_on(self) -> None:
        resource = cast(dict[str, Any], get_resource("audit_logs", should_use_incremental_field=True))

        assert resource["write_disposition"] == {"disposition": "merge", "strategy": "upsert"}
        incremental = resource["endpoint"]["incremental"]
        assert incremental["start_param"] == "starting_on"
        assert incremental["cursor_path"] == "timestamp"
        assert incremental["convert"] is _format_rfc3339

    @parameterized.expand([("customers",), ("products",), ("packages",), ("billable_metrics",), ("plans",), ("usage",)])
    def test_endpoints_without_a_time_filter_never_go_incremental(self, endpoint) -> None:
        # Metronome exposes no created/updated filter on these, so an "incremental" sync would
        # still fetch every page and cost the same as a full refresh.
        resource = cast(dict[str, Any], get_resource(endpoint, should_use_incremental_field=True))

        assert resource["write_disposition"] == "replace"
        assert "incremental" not in resource["endpoint"]

    @parameterized.expand(
        [
            ("products", {"archive_filter": "ALL"}),
            ("packages", {"archive_filter": "ALL"}),
            # The rate cards endpoint takes no filters but still expects a JSON document.
            ("rate_cards", {}),
        ]
    )
    def test_post_endpoints_send_filters_in_the_body_and_paginate_in_the_query(self, endpoint, expected_body) -> None:
        resource = cast(dict[str, Any], get_resource(endpoint, should_use_incremental_field=False))

        assert resource["endpoint"]["method"] == "post"
        assert resource["endpoint"]["json"] == expected_body
        assert resource["endpoint"]["params"] == {"limit": 100}

    @parameterized.expand([("usage",), ("usage_daily",), ("usage_hourly",)])
    def test_usage_endpoints_page_by_cursor_and_send_no_page_size(self, endpoint) -> None:
        # `POST /v1/usage` takes `next_page` in the query string but accepts no `limit`, and it
        # rejects the whole request when `limit` is present. Answering that by dropping the cursor
        # instead of the page size would import the first page and report success.
        resource = cast(
            dict[str, Any],
            get_resource(endpoint, should_use_incremental_field=False, window_starting_on=EPOCH_RFC_3339),
        )

        assert resource["endpoint"]["params"] == {}
        assert isinstance(resource["endpoint"]["paginator"], MetronomeCursorPaginator)

    @parameterized.expand([("usage",), ("usage_daily",), ("usage_hourly",)])
    def test_usage_value_is_typed_as_a_float(self, endpoint) -> None:
        # A batch of whole numbers infers an integer column, and the first fractional usage amount
        # after that no longer fits it, which fails the sync and turns the schema off.
        resource = cast(
            dict[str, Any],
            get_resource(endpoint, should_use_incremental_field=False, window_starting_on=EPOCH_RFC_3339),
        )
        data_map = resource["data_map"]

        assert isinstance(data_map({"value": 7})["value"], float)
        # No usage matched the period, which is not the same as none of it costing anything.
        assert data_map({"value": None})["value"] is None

    @parameterized.expand([("invoices",), ("contracts",)])
    def test_get_resource_rejects_fanout_endpoints(self, endpoint) -> None:
        with pytest.raises(ValueError, match="Fan-out endpoint"):
            get_resource(endpoint, should_use_incremental_field=False)

    @parameterized.expand([("usage_daily", "DAY"), ("usage_hourly", "HOUR")])
    def test_bucketed_usage_merges_on_a_body_window_with_no_injected_param(self, endpoint, window_size) -> None:
        resource = cast(
            dict[str, Any],
            get_resource(endpoint, should_use_incremental_field=True, window_starting_on="2026-01-01T00:00:00Z"),
        )

        assert resource["write_disposition"] == {"disposition": "merge", "strategy": "upsert"}
        # The window rides the body, which the framework's incremental config cannot reach.
        assert "incremental" not in resource["endpoint"]
        body = resource["endpoint"]["json"]
        assert body["window_size"] == window_size
        assert body["starting_on"] == "2026-01-01T00:00:00Z"
        assert body["ending_before"] > "2026-01-01T00:00:00Z"
        # An hourly table asks for whole days too; Metronome 400s on a bound off UTC midnight.
        assert body["ending_before"].endswith("T00:00:00Z")

    @parameterized.expand(
        [
            ("a_full_day_is_left_alone", "2026-09-03T00:00:00Z", "2026-09-04T00:00:00Z", "2026-09-03T00:00:00Z"),
            (
                "a_shorter_window_backs_the_start_off",
                "2026-09-04T00:00:00Z",
                "2026-09-04T00:00:00Z",
                "2026-09-03T00:00:00Z",
            ),
        ]
    )
    def test_clamp_window_start_holds_the_one_day_minimum(self, _name, starting_on, ending_before, expected) -> None:
        # Metronome rejects a window shorter than a day, so the end bound reaching the start has to
        # widen the request rather than send one the vendor answers with a 400.
        assert _clamp_window_start(starting_on, ending_before) == expected

    @parameterized.expand([("usage_daily",), ("usage_hourly",)])
    def test_get_resource_rejects_a_bucketed_endpoint_with_no_lower_bound(self, endpoint) -> None:
        with pytest.raises(ValueError, match="needs a resolved"):
            get_resource(endpoint, should_use_incremental_field=True)


class _FakeUsageClient:
    """Stands in for a `RESTClient`: one customer list, then one usage walk per customer."""

    def __init__(self, customer_pages, rows_by_customer, page_cursors=(), gates=None) -> None:
        self.customer_pages = customer_pages
        self.rows_by_customer = rows_by_customer
        self.page_cursors = list(page_cursors)
        # A customer listed here answers only once its event is set.
        self.gates: dict[str, threading.Event] = gates or {}
        self.usage_bodies: list[dict[str, Any]] = []

    def paginate(self, path, **kwargs):
        if path == "/v1/customers":
            hook = kwargs.get("resume_hook")
            for index, page in enumerate(self.customer_pages):
                yield page
                # `RESTClient` offers the next page's cursor once the consumer asks for it.
                if hook is not None:
                    cursor = self.page_cursors[index] if index < len(self.page_cursors) else None
                    hook({"cursor": cursor} if cursor else None)
            return
        body = kwargs["json"]
        self.usage_bodies.append(body)
        customer_id = body["customer_ids"][0]
        if customer_id in self.gates:
            self.gates[customer_id].wait(timeout=10)
        yield self.rows_by_customer[customer_id]


class _FakeClients:
    def __init__(self, client) -> None:
        self._client = client

    def get(self):
        return self._client


class TestMetronomeParallelUsage:
    def _run(self, client, walk, commit=None, endpoint="usage_daily"):
        return list(
            _parallel_usage_pages(
                cast(Any, _FakeClients(client)),
                METRONOME_ENDPOINTS[endpoint],
                {"window_size": "DAY"},
                walk,
                commit or (lambda cursor, completed: None),
            )
        )

    def _walk_events(self, client, events: list[str], safe_point=None):
        def stage(cursor, completed) -> None:
            events.append(f"stage:{','.join(sorted(completed))}")

        def reach_safe_point() -> None:
            events.append("safe_point")
            if safe_point is not None:
                safe_point()

        return _parallel_usage_pages(
            cast(Any, _FakeClients(client)),
            METRONOME_ENDPOINTS["usage"],
            {"window_size": "NONE"},
            MetronomeWalkStart(),
            stage,
            reach_safe_point,
        )

    def test_a_hand_off_after_the_first_batch_keeps_its_checkpoint(self) -> None:
        # The pipeline commits what is staged when it has written a batch, and it can then end the
        # attempt at once. A checkpoint staged after the yield is never committed on that path, so
        # every attempt of a slow walk starts again at the first customer.
        staged: list[tuple[Any, tuple[str, ...]]] = []
        committed: list[tuple[Any, tuple[str, ...]]] = []
        client = _FakeUsageClient([[{"id": "c1"}, {"id": "c2"}]], {"c1": [{"value": 1}], "c2": [{"value": 2}]})

        with patch(f"{TRANSPORT}.USAGE_COALESCE_ROWS", 1):
            walk = _parallel_usage_pages(
                cast(Any, _FakeClients(client)),
                METRONOME_ENDPOINTS["usage"],
                {"window_size": "NONE"},
                MetronomeWalkStart(),
                lambda cursor, completed: staged.append((cursor, completed)),
            )
            first_batch = next(walk)
            committed.extend(staged[-1:])
            walk.close()

        assert first_batch == [{"value": 1.0}]
        assert committed == [(None, ("c1",))]

    @parameterized.expand(
        [
            # A checkpoint is staged only when every row it covers is yielded or about to be.
            (
                "rows_then_none",
                {"c1": [{"value": 1}], "c2": []},
                ["safe_point", "safe_point", "stage:c1,c2", "yield:1"],
            ),
            # A customer with no usage never reaches a yield, so it advances at a safe point.
            ("none_then_none", {"c1": [], "c2": []}, ["stage:c1", "safe_point", "stage:c1,c2", "safe_point"]),
            (
                "none_then_rows",
                {"c1": [], "c2": [{"value": 2}]},
                ["stage:c1", "safe_point", "safe_point", "stage:c1,c2", "yield:1"],
            ),
        ]
    )
    def test_customers_with_no_usage_advance_the_checkpoint(self, _name, rows_by_customer, expected) -> None:
        events: list[str] = []
        client = _FakeUsageClient([[{"id": "c1"}, {"id": "c2"}]], rows_by_customer)

        for batch in self._walk_events(client, events):
            events.append(f"yield:{len(batch)}")

        assert events == expected

    @parameterized.expand(
        [
            # The shutdown is seen when a customer finishes.
            ("after_a_customer", 1, {}),
            # The shutdown is seen while the next customer is still being walked.
            ("during_a_slow_customer", 2, {"c2": threading.Event()}),
        ]
    )
    def test_a_shutdown_hands_over_the_finished_customers(self, _name, shutdown_on_call, gates) -> None:
        events: list[str] = []
        calls = 0

        def safe_point() -> None:
            nonlocal calls
            calls += 1
            if calls >= shutdown_on_call:
                raise WorkerShuttingDownError("id", "type", "queue", 1, None, None)

        client = _FakeUsageClient(
            [[{"id": "c1"}, {"id": "c2"}]], {"c1": [{"value": 1}], "c2": [{"value": 2}]}, gates=gates
        )

        try:
            with (
                patch(f"{TRANSPORT}.USAGE_SHUTDOWN_POLL_SECONDS", 0.01),
                patch(f"{TRANSPORT}.USAGE_CUSTOMER_CONCURRENCY", 1),
                pytest.raises(WorkerShuttingDownError),
            ):
                for batch in self._walk_events(client, events, safe_point):
                    events.append(f"yield:{len(batch)}")
        finally:
            for gate in gates.values():
                gate.set()

        assert events[-2:] == ["stage:c1", "yield:1"]
        assert "stage:c1,c2" not in events

    def test_the_second_page_checkpoints_the_cursor_that_fetched_it(self) -> None:
        # `RESTClient.paginate` advances a deep copy of the paginator, so reading the cursor off the
        # instance here would leave it stuck and a resumed run would restart at the first page.
        client = _FakeUsageClient(
            [[{"id": "c1"}], [{"id": "c2"}]],
            {"c1": [{"value": 1}], "c2": [{"value": 2}]},
            page_cursors=["cursor-page-2"],
        )
        commits: list[tuple[Any, tuple[str, ...]]] = []

        self._run(client, MetronomeWalkStart(), commit=lambda cursor, done: commits.append((cursor, done)))

        assert commits == [(None, ("c1",)), ("cursor-page-2", ("c2",))]

    @parameterized.expand([("null", None), ("empty", "")])
    def test_a_customer_with_no_id_fails_the_walk(self, _name, bad_id) -> None:
        # `str(None)` would ask Metronome for a customer called "None", and skipping the row would
        # drop that customer's usage from the table with no signal.
        client = _FakeUsageClient([[{"id": bad_id}]], {})

        with pytest.raises(ValueError, match="no id"):
            self._run(client, MetronomeWalkStart())

    def test_a_cancelled_walk_stops_at_the_next_page(self) -> None:
        # `cancel_futures` only drops walks that never started, so one already running has to stop
        # itself, or it keeps spending the account's request budget after the consumer has gone and
        # holds the pool's threads open on the way out.
        pages_served: list[int] = []

        class _Client:
            def paginate(self, path, **kwargs):
                for index in range(5):
                    pages_served.append(index)
                    yield [{"value": index}]

        cancelled = threading.Event()
        cancelled.set()

        with pytest.raises(_WalkCancelled):
            _usage_rows_for_customer(cast(Any, _Client()), METRONOME_ENDPOINTS["usage_daily"], {}, "c1", cancelled)

        # It raises rather than returning what it had: the checkpoint records whole customers, so a
        # partial one must never be mistakable for a finished one.
        assert pages_served == [0]


class TestMetronomeSourceResponse:
    @parameterized.expand(
        [
            ("customers", ["id"], "created_at", "asc"),
            ("audit_logs", ["id"], "timestamp", "asc"),
            ("pricing_units", ["id"], None, "asc"),
            ("plans", ["id"], None, "asc"),
            ("usage", ["customer_id", "billable_metric_id"], None, "asc"),
            # Bucketed usage arrives grouped by customer rather than by period, so its watermark
            # may only commit once the whole walk has finished.
            ("usage_daily", ["customer_id", "billable_metric_id", "start_timestamp"], "start_timestamp", "desc"),
            ("usage_hourly", ["customer_id", "billable_metric_id", "start_timestamp"], "start_timestamp", "desc"),
        ]
    )
    @patch(f"{TRANSPORT}.rest_api_resource")
    def test_top_level_response_shape(self, endpoint, primary_keys, partition_key, sort_mode, _mock) -> None:
        response = metronome_source(api_key="tok", endpoint=endpoint, team_id=1, job_id="job-1")

        assert response.primary_keys == primary_keys
        assert response.partition_keys == ([partition_key] if partition_key else None)
        assert response.sort_mode == sort_mode
        # Each of these tables walks the resume path, whose checkpoint advances per page, so the
        # batcher must flush one page at a time or a resumed sync appends past unflushed pages.
        assert response.chunk_size == 1

    @parameterized.expand(
        [
            (
                "a_watermark_is_floored_to_the_day",
                "usage_daily",
                datetime(2026, 3, 14, 15, 9, 26, tzinfo=UTC),
                None,
                "2026-03-14T00:00:00Z",
            ),
            (
                "an_hourly_watermark_floors_to_utc_midnight_too",
                "usage_hourly",
                datetime(2026, 3, 14, 15, 9, 26, tzinfo=UTC),
                None,
                "2026-03-14T00:00:00Z",
            ),
            (
                "a_first_sync_reaches_back_by_the_configured_depth",
                "usage_daily",
                None,
                timedelta(days=90),
                "2026-06-05T00:00:00Z",
            ),
            (
                "an_unrecorded_first_sync_falls_back_to_the_daily_bound",
                "usage_daily",
                None,
                None,
                "2025-09-03T00:00:00Z",
            ),
            (
                "an_unrecorded_first_sync_falls_back_to_the_hourly_bound",
                "usage_hourly",
                None,
                None,
                "2026-08-04T00:00:00Z",
            ),
            # The window runs to the next midnight, so the day in progress is inside it.
            (
                "a_watermark_inside_today_still_asks_for_today",
                "usage_daily",
                NOW,
                None,
                "2026-09-03T00:00:00Z",
            ),
        ]
    )
    @patch(f"{TRANSPORT}._parallel_usage_pages")
    def test_bucketed_usage_window_starts_where_the_table_left_off(
        self, _name, endpoint, watermark, usage_history, expected_start, mock_parallel
    ) -> None:
        # An unaligned lower bound asks Metronome for part of a period the table already holds, and
        # the partial aggregate that comes back upserts as a second row, because the period start
        # is part of the primary key.
        with time_machine.travel(NOW, tick=False):
            metronome_source(
                api_key="tok",
                endpoint=endpoint,
                team_id=1,
                job_id="job-1",
                should_use_incremental_field=watermark is not None,
                db_incremental_field_last_value=watermark,
                usage_history=usage_history,
            ).items()

        body = mock_parallel.call_args.args[2]
        assert body["starting_on"] == expected_start

    def test_resume_state_seeds_the_paginator_cursor(self) -> None:
        result = _driver().run(
            "customers",
            [ScriptedResponse(json={"data": [{"id": "cust_1"}]})],
            resume_state=MetronomeResumeConfig(next_page="cursor-9"),
        )

        assert result.raised is None
        assert result.params("next_page") == ["cursor-9"]

    @parameterized.expand(
        [
            # Stored a cutoff: replay that exact window and resume where the customer list had
            # reached, keeping the key.
            (
                "with_stored_window",
                MetronomeResumeConfig(parent_cursor="cursor-9", ending_before="2020-06-01T00:00:00Z"),
                "2020-06-01T00:00:00Z",
                "cursor-9",
                False,
            ),
            # A checkpoint written before the cutoff was stored carries none, so the walk restarts
            # with a fresh window and no seeded cursor rather than mixing two windows. The stale key
            # is cleared so the pipeline's own resume probe doesn't append onto the partial table.
            ("pre_window_checkpoint", MetronomeResumeConfig(parent_cursor="cursor-9"), None, None, True),
        ]
    )
    def test_resumed_usage_run_pins_the_window(
        self,
        _name,
        resume_state,
        expected_window,
        expected_parent_cursor,
        expect_state_cleared,
    ) -> None:
        result = _driver().run(
            "usage",
            [
                ScriptedResponse(json={"data": [{"id": "c1"}]}),
                ScriptedResponse(json={"data": [{"value": 1}]}),
            ],
            resume_state=resume_state,
        )

        assert result.raised is None
        body = result.requests[1].json()
        if expected_window is not None:
            assert body["ending_before"] == expected_window
        else:
            assert body["ending_before"] > EPOCH_RFC_3339
        assert result.requests[0].param("next_page") == expected_parent_cursor
        if expect_state_cleared:
            empty_result = _driver().run(
                "usage",
                [ScriptedResponse(json={"data": []})],
                resume_state=resume_state,
            )
            assert empty_result.raised is None
            assert empty_result.final_state is None
        else:
            assert result.final_state is not None

    def test_usage_checkpoint_saves_the_window_it_synced_with(self) -> None:
        # The cutoff written into the request body and the cutoff saved for a resume must be the
        # same instant, or a retry can't replay the identical window.
        result = _driver().run(
            "usage",
            [
                ScriptedResponse(json={"data": [{"id": "c1"}]}),
                ScriptedResponse(json={"data": [{"value": 1}]}),
            ],
            resume_state=MetronomeResumeConfig(
                parent_cursor="cursor-3",
                ending_before="2026-09-04T00:00:00Z",
                starting_on=EPOCH_RFC_3339,
            ),
        )

        assert result.raised is None
        assert result.requests[0].param("next_page") == "cursor-3"
        synced_body = result.requests[1].json()
        assert result.saved_states == [
            MetronomeResumeConfig(
                ending_before=synced_body["ending_before"],
                starting_on=synced_body["starting_on"],
                parent_cursor="cursor-3",
                completed_customers=("c1",),
            )
        ]

    def test_a_400_mid_pagination_is_non_retryable(self) -> None:
        # A `next_page` cursor is present on every request past the first page of a customer's
        # usage walk. The checkpoint only advances once a customer's walk finishes, so a retry
        # re-walks this customer from page one and reaches the same cursor again, 400ing the same
        # way forever.
        result = _driver().run(
            "usage",
            [
                ScriptedResponse(json={"data": [{"id": "c1"}]}),
                ScriptedResponse(json={"data": [{"value": 1}], "next_page": "cursor-2"}),
                ScriptedResponse(status=400),
            ],
        )

        assert result.raised is not None
        assert error_message_matches(str(result.raised), MetronomeSource().get_non_retryable_errors())

    def test_a_400_on_the_first_usage_page_stays_retryable(self) -> None:
        # The first page of a usage walk carries no cursor, so a 400 there is a different failure
        # (e.g. the window-alignment bug this source already guards against) and must still surface
        # rather than being swallowed as the mid-pagination rejection.
        result = _driver().run(
            "usage",
            [
                ScriptedResponse(json={"data": [{"id": "c1"}]}),
                ScriptedResponse(status=400),
            ],
        )

        assert result.raised is not None
        assert not error_message_matches(str(result.raised), MetronomeSource().get_non_retryable_errors())

    @patch(f"{TRANSPORT}._parallel_usage_pages")
    def test_a_finished_customer_list_checkpoints_nothing(self, mock_parallel) -> None:
        # The last page commits with no cursor and nothing outstanding. Persisting that would make
        # the next attempt resume into a walk with everything still to do.
        manager = MagicMock()
        manager.can_resume.return_value = False

        metronome_source(
            api_key="tok", endpoint="usage", team_id=1, job_id="job-1", resumable_source_manager=manager
        ).items()
        mock_parallel.call_args.args[4](None, ())

        assert manager.save_state.called is False

    def test_a_resumed_invoices_walk_skips_the_customers_it_already_wrote(self) -> None:
        # A large account's invoice walk runs for hours, longer than a worker lives between restarts,
        # so a resumed attempt has to skip the customers already written or the table never finishes.
        customers = ScriptedResponse(json={"data": [{"id": "c1"}, {"id": "c2"}], "next_page": None})
        first = _driver().run(
            "invoices",
            [customers, ScriptedResponse(json={"data": [{"id": "inv_1", "customer_id": "c1"}], "next_page": None})],
        )
        assert first.raised is not None
        assert first.final_state is not None

        resumed = _driver().run(
            "invoices",
            [customers, ScriptedResponse(json={"data": [{"id": "inv_2", "customer_id": "c2"}], "next_page": None})],
            resume_state=first.final_state,
        )

        assert resumed.raised is None
        assert resumed.paths == ["/v1/customers", "/v1/customers/c2/invoices"]
        assert [row["id"] for row in resumed.rows] == ["inv_2"]


class TestMetronomeBodyFanout:
    @patch(f"{TRANSPORT}._rest_client")
    def test_contracts_are_requested_once_per_customer_with_the_id_in_the_body(self, mock_client_factory) -> None:
        client = MagicMock()
        client.paginate.side_effect = [
            # Parent customers, across two pages.
            iter([[{"id": "cust_1"}], [{"id": "cust_2"}]]),
            iter([[{"id": "contract_1", "customer_id": "cust_1"}]]),
            iter([[{"id": "contract_2", "customer_id": "cust_2"}]]),
        ]
        mock_client_factory.return_value = client

        response = metronome_source(api_key="tok", endpoint="contracts", team_id=1, job_id="job-1")
        pages = list(cast(Any, response.items()))

        assert pages == [
            [{"id": "contract_1", "customer_id": "cust_1"}],
            [{"id": "contract_2", "customer_id": "cust_2"}],
        ]
        # Fan-out tables don't resume, so they keep the default chunk size — a per-page flush here
        # would cost a Delta commit per page on the largest tables for no durability gain.
        assert response.chunk_size is None
        child_calls = client.paginate.call_args_list[1:]
        assert [call.kwargs["json"] for call in child_calls] == [
            {"include_archived": True, "customer_id": "cust_1"},
            {"include_archived": True, "customer_id": "cust_2"},
        ]
        assert {call.args[0] for call in child_calls} == {"/v2/contracts/list"}

    @patch(f"{TRANSPORT}._rest_client")
    def test_customer_without_an_id_is_skipped(self, mock_client_factory) -> None:
        client = MagicMock()
        client.paginate.side_effect = [iter([[{"name": "no id here"}]])]
        mock_client_factory.return_value = client

        response = metronome_source(api_key="tok", endpoint="contracts", team_id=1, job_id="job-1")

        assert list(cast(Any, response.items())) == []
        assert client.paginate.call_count == 1


class TestMetronomeNewFanoutTables:
    def test_contract_rate_schedules_walk_each_live_contract_with_both_ids_in_the_body(self) -> None:
        result = _driver().run(
            "contract_rate_schedules",
            [
                ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
                ScriptedResponse(
                    json={
                        "data": [
                            {"id": "contract_1", "customer_id": "cust_1"},
                            # An archived contract bills nothing, so it is never asked for rates.
                            {"id": "contract_2", "customer_id": "cust_1", "archived_at": "2026-01-01T00:00:00Z"},
                        ]
                    }
                ),
                ScriptedResponse(
                    json={
                        "data": [
                            {"rate_card_id": "rc_1", "product_id": "p1", "starting_at": "2026-01-01T00:00:00Z"},
                        ],
                        "next_page": "cursor-2",
                    }
                ),
                ScriptedResponse(
                    json={
                        "data": [
                            {
                                "rate_card_id": "rc_1",
                                "product_id": "p1",
                                "starting_at": "2026-01-01T00:00:00Z",
                                "pricing_group_values": {"region": "eu", "cloud": "aws"},
                            },
                        ],
                        "next_page": None,
                    }
                ),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/v1/customers",
            "/v2/contracts/list",
            "/v1/contracts/getContractRateSchedule",
            "/v1/contracts/getContractRateSchedule",
        ]
        assert [request.json() for request in result.requests[2:]] == [
            {"customer_id": "cust_1", "contract_id": "contract_1"},
            {"customer_id": "cust_1", "contract_id": "contract_1"},
        ]
        assert result.params("next_page")[2:] == [None, "cursor-2"]
        # The rows never echo the contract they were asked for, and the pricing group is an object,
        # so both have to be added for the primary key to identify a row.
        assert [(row["contract_id"], row["customer_id"], row["pricing_group_key"]) for row in result.rows] == [
            ("contract_1", "cust_1", "{}"),
            ("contract_1", "cust_1", '{"cloud":"aws","region":"eu"}'),
        ]

    def test_rate_card_rate_schedules_ask_for_the_whole_schedule_of_each_rate_card(self) -> None:
        result = _driver().run(
            "rate_card_rate_schedules",
            [
                ScriptedResponse(json={"data": [{"id": "rc_1"}, {"id": "rc_2"}], "next_page": None}),
                ScriptedResponse(json={"data": [{"product_id": "p1", "starting_at": "2026-01-01T00:00:00Z"}]}),
                ScriptedResponse(json={"data": []}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/v1/contract-pricing/rate-cards/list",
            "/v1/contract-pricing/rate-cards/getRateSchedule",
            "/v1/contract-pricing/rate-cards/getRateSchedule",
        ]
        # The rate card list is a POST that still expects a JSON document.
        assert result.requests[0].json() == {}
        assert [request.json() for request in result.requests[1:]] == [
            {"starting_at": "1970-01-01T00:00:00Z", "rate_card_id": "rc_1"},
            {"starting_at": "1970-01-01T00:00:00Z", "rate_card_id": "rc_2"},
        ]
        assert result.params("limit")[1:] == ["100", "100"]
        assert [(row["rate_card_id"], row["product_id"]) for row in result.rows] == [("rc_1", "p1")]

    @parameterized.expand(
        [
            ("balances", "/v1/contracts/customerBalances/list", ("include_ledgers", "include_balance")),
            ("historical_balances", "/v1/contracts/historicalBalances/list", ("include_ledgers",)),
        ]
    )
    def test_balances_page_through_the_body_and_keep_the_customer(self, endpoint, path, flags) -> None:
        # The endpoint reads `limit` and `next_page` from the body only. A cursor sent in the query
        # string would be ignored, and the walk would ask for the first page again forever.
        result = _driver().run(
            endpoint,
            [
                ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
                ScriptedResponse(json={"data": [{"id": "commit_1", "type": "PREPAID"}], "next_page": "cursor-2"}),
                ScriptedResponse(json={"data": [{"id": "credit_1", "type": "CREDIT"}], "next_page": None}),
            ],
        )

        assert result.raised is None
        assert result.paths[1:] == [path, path]
        bodies = [request.json() for request in result.requests[1:]]
        assert [body.get("next_page") for body in bodies] == [None, "cursor-2"]
        assert {body["limit"] for body in bodies} == {25}
        assert {body["customer_id"] for body in bodies} == {"cust_1"}
        assert all(body[flag] is True for body in bodies for flag in flags)
        assert result.params("limit")[1:] == [None, None]
        assert result.params("next_page")[1:] == [None, None]
        assert [(row["customer_id"], row["id"]) for row in result.rows] == [
            ("cust_1", "commit_1"),
            ("cust_1", "credit_1"),
        ]

    @parameterized.expand(
        [
            # A first sync reaches back a year, from the UTC midnight before it.
            ("first_sync", {}, "2025-09-03T00:00:00Z", "2026-09-04T00:00:00Z"),
            # The watermark arrives already moved back by the lookback, and lands mid-day. Asking
            # from mid-day would return a partial day as a second row under a different key.
            (
                "incremental",
                {
                    "should_use_incremental_field": True,
                    "incremental_field": "breakdown_start_timestamp",
                    "db_incremental_field_last_value": "2026-08-27T15:00:00Z",
                },
                "2026-08-27T00:00:00Z",
                "2026-09-04T00:00:00Z",
            ),
            # A resumed attempt replays the window its checkpoint stored, so one table never mixes
            # breakdowns cut off at two different instants.
            (
                "resumed",
                {
                    "resume_state": MetronomeResumeConfig(
                        starting_on="2026-08-01T00:00:00Z",
                        ending_before="2026-09-02T00:00:00Z",
                    )
                },
                "2026-08-01T00:00:00Z",
                "2026-09-02T00:00:00Z",
            ),
        ]
    )
    def test_invoice_breakdowns_ask_for_whole_days_from_the_watermark(
        self, _name, inputs, starting_on, ending_before
    ) -> None:
        with time_machine.travel(NOW, tick=False):
            result = _driver().run(
                "invoice_breakdowns",
                [
                    ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
                    ScriptedResponse(
                        json={
                            "data": [{"id": "inv_1", "breakdown_start_timestamp": "2026-09-02T00:00:00Z"}],
                            "next_page": None,
                        }
                    ),
                ],
                **inputs,
            )

        assert result.raised is None
        assert result.paths == ["/v1/customers", "/v1/customers/cust_1/invoices/breakdowns"]
        breakdown_query = result.queries[1]
        assert breakdown_query["starting_on"] == (starting_on,)
        # The day in progress is included, so the newest day is never a full period behind.
        assert breakdown_query["ending_before"] == (ending_before,)
        assert breakdown_query["window_size"] == ("DAY",)
        assert [row["id"] for row in result.rows] == ["inv_1"]

    def test_contract_edits_ask_once_per_contract_and_keep_the_contract(self) -> None:
        result = _driver().run(
            "contract_edits",
            [
                ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
                ScriptedResponse(
                    json={
                        "data": [
                            {"id": "contract_1", "customer_id": "cust_1"},
                            # Archived contracts keep their edit history.
                            {"id": "contract_2", "customer_id": "cust_1", "archived_at": "2026-01-01T00:00:00Z"},
                        ]
                    }
                ),
                ScriptedResponse(json={"data": [{"id": "edit_1", "timestamp": "2026-01-02T00:00:00Z"}]}),
                ScriptedResponse(json={"data": [{"id": "edit_2", "timestamp": "2026-01-03T00:00:00Z"}]}),
            ],
        )

        assert result.raised is None
        assert result.paths[2:] == ["/v2/contracts/getEditHistory"] * 2
        assert [request.json() for request in result.requests[2:]] == [
            {"customer_id": "cust_1", "contract_id": "contract_1"},
            {"customer_id": "cust_1", "contract_id": "contract_2"},
        ]
        assert result.params("limit")[2:] == [None, None]
        assert [(row["contract_id"], row["id"]) for row in result.rows] == [
            ("contract_1", "edit_1"),
            ("contract_2", "edit_2"),
        ]

    def test_empty_subscription_histories_still_reach_a_safe_point(self) -> None:
        subscriptions = [{"id": f"sub_{index}", "quantity_management_mode": "SEAT_BASED"} for index in range(6)]
        script = [
            ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
            ScriptedResponse(
                json={"data": [{"id": "contract_1", "customer_id": "cust_1", "subscriptions": subscriptions}]}
            ),
            *[ScriptedResponse(json={"data": [], "next_page": None})] * len(subscriptions),
        ]
        source = MetronomeSource()
        inputs = source_inputs("subscription_seats_history")
        with (
            scripted_network(script) as network,
            activate_safe_point(network.note_progress, covers_framework_checkpoints=False),
        ):
            response = source.source_for_pipeline(
                source.parse_config({"api_key": "tok"}), source.get_resumable_source_manager(inputs), inputs
            )
            assert list(cast(Any, response.items())) == []

        assert len(network.requests_log) == 2 + len(subscriptions)
        assert network.longest_run_without_progress <= 3

    def test_seats_history_walks_seat_based_subscriptions_with_the_cursor_in_the_body(self) -> None:
        result = _driver().run(
            "subscription_seats_history",
            [
                ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
                ScriptedResponse(
                    json={
                        "data": [
                            {
                                "id": "contract_1",
                                "customer_id": "cust_1",
                                "subscriptions": [
                                    {"id": "sub_seats", "quantity_management_mode": "SEAT_BASED"},
                                    # Only seat-based subscriptions have seats to ask for.
                                    {"id": "sub_qty", "quantity_management_mode": "QUANTITY_ONLY"},
                                ],
                            },
                            {"id": "contract_2", "customer_id": "cust_1"},
                        ]
                    }
                ),
                ScriptedResponse(
                    json={
                        "data": [{"starting_at": "2026-01-01T00:00:00Z", "total_quantity": 5}],
                        "next_page": "cursor-2",
                    }
                ),
                ScriptedResponse(
                    json={"data": [{"starting_at": "2026-02-01T00:00:00Z", "total_quantity": 3}], "next_page": None}
                ),
            ],
        )

        assert result.raised is None
        assert result.paths[2:] == ["/v1/contracts/getSubscriptionSeatsHistory"] * 2
        # The endpoint reads its cursor from a body field named `cursor`, and caps `limit` at 10.
        assert [request.json() for request in result.requests[2:]] == [
            {"limit": 10, "customer_id": "cust_1", "contract_id": "contract_1", "subscription_id": "sub_seats"},
            {
                "limit": 10,
                "customer_id": "cust_1",
                "contract_id": "contract_1",
                "subscription_id": "sub_seats",
                "cursor": "cursor-2",
            },
        ]
        assert [(row["contract_id"], row["subscription_id"], row["starting_at"]) for row in result.rows] == [
            ("contract_1", "sub_seats", "2026-01-01T00:00:00Z"),
            ("contract_1", "sub_seats", "2026-02-01T00:00:00Z"),
        ]

    @parameterized.expand(
        [
            (
                "history_rows_carry_the_subscription_and_its_pricing_unit",
                {
                    "subscription_id": "sub_1",
                    "fiat_credit_type_id": "usd",
                    "history": [
                        {"starting_at": "2026-01-01T00:00:00Z", "data": [{"quantity": 2}]},
                        {"starting_at": "2026-02-01T00:00:00Z", "data": [{"quantity": 4}]},
                    ],
                },
                [("sub_1", "2026-01-01T00:00:00Z", "usd"), ("sub_1", "2026-02-01T00:00:00Z", "usd")],
            ),
            # A subscription with no past period yet is not a changed response shape.
            ("no_history_yet_is_zero_rows", {"subscription_id": "sub_1"}, []),
        ]
    )
    def test_quantity_history_unpacks_the_periods_of_each_subscription(self, _name, data, expected) -> None:
        result = _driver().run(
            "subscription_quantity_history",
            [
                ScriptedResponse(json={"data": [{"id": "cust_1"}], "next_page": None}),
                ScriptedResponse(
                    json={
                        "data": [
                            {
                                "id": "contract_1",
                                "customer_id": "cust_1",
                                "subscriptions": [
                                    {"id": "sub_1", "fiat_credit_type_id": "usd"},
                                    # An item without an id can't be asked for.
                                    {"name": "no id"},
                                ],
                            }
                        ]
                    }
                ),
                ScriptedResponse(json={"data": data}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/v1/customers",
            "/v2/contracts/list",
            "/v1/contracts/getSubscriptionQuantityHistory",
        ]
        assert result.requests[2].json() == {
            "customer_id": "cust_1",
            "contract_id": "contract_1",
            "subscription_id": "sub_1",
        }
        assert [(row["subscription_id"], row["starting_at"], row["fiat_credit_type_id"]) for row in result.rows] == (
            expected
        )
        assert all(row["contract_id"] == "contract_1" for row in result.rows)


class TestMetronomeCredentials:
    @parameterized.expand(
        [
            (200, True, None),
        ]
    )
    def test_status_maps_to_message(self, status_code, expected_valid, expected_message) -> None:
        # Metronome's own auth docs say a rejected token comes back as "a 401 or 403", so both
        # codes have to land on the same message.
        with scripted_network(always(ScriptedResponse(status=status_code))) as network:
            result = validate_credentials("tok")

        assert result == (expected_valid, expected_message)
        assert {request.path for request in network.requests_log} == {"/v1/customers"}
        assert {request.param("limit") for request in network.requests_log} == {"1"}
        assert {request.headers["authorization"] for request in network.requests_log} == {"Bearer tok"}

    def test_unreachable_host_is_not_reported_as_a_bad_token(self) -> None:
        with scripted_network(always(requests.ConnectionError("boom"))) as network:
            valid, message = validate_credentials("tok")

        assert {request.path for request in network.requests_log} == {"/v1/customers"}
        assert valid is False
        assert message == "Couldn't reach Metronome to validate the API token. Check your connection and try again."


class TestMetronomeSchemas:
    def _schema(self, name: str):
        source = MetronomeSource()
        config = source.parse_config({"api_key": "tok"})
        return {schema.name: schema for schema in source.get_schemas(config, team_id=1)}[name]

    @parameterized.expand(
        [
            ("usage_daily", USAGE_DAILY_LOOKBACK_SECONDS, "start_timestamp"),
            ("usage_hourly", USAGE_HOURLY_LOOKBACK_SECONDS, "start_timestamp"),
            ("invoice_breakdowns", INVOICE_BREAKDOWNS_LOOKBACK_SECONDS, "breakdown_start_timestamp"),
        ]
    )
    def test_windowed_tables_merge_incrementally_and_start_off(self, name, lookback_seconds, cursor_field) -> None:
        schema = self._schema(name)

        assert schema.supports_incremental is True
        # Appending would duplicate every period the lookback re-reads.
        assert schema.supports_append is False
        assert [field["field"] for field in schema.incremental_fields] == [cursor_field]
        assert schema.should_sync_default is False
        assert schema.default_incremental_lookback_seconds == lookback_seconds

    @parameterized.expand(
        [
            ("hourly_default", "usage_hourly", None, None, 30),
            ("hourly_chosen", "usage_hourly", 7, None, 7),
            ("daily_default", "usage_daily", None, None, 365),
            ("daily_chosen_reads_as_months", "usage_daily", None, 3, 365 / 4),
            # Held to the range rather than dropped, so a depth nobody can finish cannot be typed in.
            ("above_the_range_is_held_to_it", "usage_hourly", 999, None, 30),
            ("below_the_range_is_held_to_it", "usage_daily", None, 0, 365 / 12),
            ("a_table_with_no_window", "customers", 7, 3, None),
        ]
    )
    def test_the_usage_history_window_follows_the_source_setting(
        self, _name, schema_name, hourly, daily, expected_days
    ) -> None:
        window = usage_history_window(schema_name, hourly, daily)

        assert window == (timedelta(days=expected_days) if expected_days is not None else None)

    def test_a_depth_the_user_edits_reaches_the_request(self) -> None:
        # The depth is a source setting the user can change after the first sync. Reading it per run
        # is what makes an edit take effect; recording it once left the edit saved and inert.
        with time_machine.travel(NOW, tick=False):
            result = _driver(usage_daily_history_months=3).run(
                "usage_daily",
                [
                    ScriptedResponse(json={"data": [{"id": "c1"}]}),
                    ScriptedResponse(json={"data": [{"value": 1}]}),
                ],
            )

        assert result.raised is None
        assert result.requests[1].json()["starting_on"] == "2026-06-04T00:00:00Z"
