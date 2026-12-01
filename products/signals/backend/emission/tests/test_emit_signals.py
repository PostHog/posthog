import json
import uuid
import asyncio
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import time_machine
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import temporalio.worker
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from posthog.hogql import ast
from posthog.hogql.database.models import LazyJoin, StringDatabaseField

from posthog.exceptions import QuotaLimitExceeded
from posthog.models import Team
from posthog.models.comment import Comment
from posthog.sync import database_sync_to_async

from products.conversations.backend.models import Ticket
from products.ml_inference.backend.facade.contracts import DecisionResult, NoulAnswer
from products.signals.backend.artefact_schemas import Dismissal, ReportLink
from products.signals.backend.emission._prompts import ISSUE_ACTIONABILITY_PROMPT
from products.signals.backend.emission.conversations_coordinator import (
    EmitConversationsSignalsInputs,
    emit_conversations_signals_activity,
)
from products.signals.backend.emission.conversations_tickets import CONVERSATIONS_TICKETS_CONFIG
from products.signals.backend.emission.emit_signals import (
    EmitDataImportSignalsWorkflow,
    EmitSignalsActivityInputs,
    emit_data_import_signals_activity,
)
from products.signals.backend.emission.fetchers.data_warehouse import data_warehouse_record_fetcher
from products.signals.backend.emission.pipeline import (
    LLM_MAX_ATTEMPTS,
    TEMPORAL_PAYLOAD_MAX_BYTES,
    _create_message,
    _emit_signals,
    _reports_closed_to_source_state,
    _summarize_description,
    build_emitter_outputs,
    check_actionability,
    filter_actionable,
    filter_admitted,
    run_signal_pipeline,
    summarize_long_descriptions,
)
from products.signals.backend.emission.registry import SignalEmitterOutput, SignalSourceTableConfig
from products.signals.backend.enums import ReportLinkKind
from products.signals.backend.filter_expression import FilterValidationError
from products.signals.backend.models import (
    SignalEmissionRecord,
    SignalFilterCatalogVersion,
    SignalFilterSourceDefinition,
    SignalReport,
    SignalReportArtefact,
    SignalSpend,
    SignalTeamConfig,
)
from products.signals.backend.spend import signal_id_for
from products.signals.backend.trial.policy import TrialRefused

PIPELINE_MODULE_PATH = "products.signals.backend.emission.pipeline"
FETCHER_MODULE_PATH = "products.signals.backend.emission.fetchers.data_warehouse"
ACTIVITY_MODULE_PATH = "products.signals.backend.emission.emit_signals"


@pytest.fixture(autouse=True)
def no_llm_retry_delay(monkeypatch):
    monkeypatch.setattr(f"{PIPELINE_MODULE_PATH}.LLM_RETRY_INITIAL_DELAY_SECONDS", 0)


@pytest.fixture(autouse=True)
def no_trial() -> Iterator[None]:
    with (
        patch(f"{PIPELINE_MODULE_PATH}.requires_trial_accounting", return_value=False),
        patch("products.signals.backend.system_one_decision.requires_trial_accounting", return_value=False),
        patch("products.signals.backend.llm_spend.TrialLLMExecution.prepare", return_value=None),
    ):
        yield


def _make_config(**overrides: Any) -> SignalSourceTableConfig:
    defaults: dict[str, Any] = {
        "source_product": "test_product",
        "source_type": "test",
        "emitter": lambda team_id, record: SignalEmitterOutput(
            source_product="test_product",
            source_type="test",
            source_id=str(record.get("id", "unknown")),
            description=record.get("description", ""),
            weight=0.5,
            extra=record,
            existing_source_only=record.get("existing_source_only", False),
        ),
        "record_fetcher": data_warehouse_record_fetcher,
        "partition_field": "created_at",
        "fields": ("id", "description"),
    }
    return SignalSourceTableConfig(**(defaults | overrides))


def _make_llm_response(content: str | None, stop_reason: str = "end_turn") -> MagicMock:
    """Build a mock Anthropic Messages response (None content => no text blocks)."""
    response = MagicMock()
    if content is None:
        response.content = []
    else:
        block = MagicMock()
        block.type = "text"
        block.text = content
        response.content = [block]
    response.stop_reason = stop_reason
    response._request_id = None
    return response


def _make_output(
    source_id: str = "1", description: str = "test signal", extra: dict[str, Any] | None = None
) -> SignalEmitterOutput:
    return SignalEmitterOutput(
        source_product="test_product",
        source_type="test",
        source_id=source_id,
        description=description,
        weight=0.5,
        extra=extra or {},
    )


class TestQueryNewRecords:
    def test_drained_fetch_resumes_after_the_last_row_and_reports_where_it_stopped(self):
        config = _make_config(max_records=2, cursor_id_field="id")
        mock_result = MagicMock()
        mock_result.columns = ["id", "description", "__signal_window_position", "__signal_window_position_id"]
        mock_result.results = [(1, "a", 1767225600000, "1"), (2, "b", 1767225600000, "2")]
        context: dict[str, Any] = {
            "table_name": "test_table",
            "last_synced_at": "2025-01-01T00:00:00+00:00",
            "resume_after_id": "0",
            "extra": {},
            "drain_window": True,
        }

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                records = data_warehouse_record_fetcher(team=MagicMock(), config=config, context=context)

        query_arg = mock_parse.call_args[0][0]
        assert "(created_at = {last_synced_at} AND toString(id) > {resume_after_id})" in query_arg
        assert "ORDER BY created_at ASC, toString(id) ASC" in query_arg
        assert mock_parse.call_args.kwargs["placeholders"]["resume_after_id"] == ast.Constant(value="0")
        assert records == [{"id": 1, "description": "a"}, {"id": 2, "description": "b"}]
        assert (context["window_end"], context["window_end_id"], context["window_capped"]) == (
            datetime(2026, 1, 1, tzinfo=UTC),
            "2",
            True,
        )

    def test_continuous_sync_uses_partition_field_and_placeholders(self):
        config = _make_config(partition_field="updated_at")
        mock_result = MagicMock()
        mock_result.columns = ["id", "name"]
        mock_result.results = [(1, "alice")]

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                records = data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={"table_name": "test_table", "last_synced_at": "2025-01-01T00:00:00Z", "extra": {}},
                )

        query_arg = mock_parse.call_args[0][0]
        assert "updated_at > {last_synced_at}" in query_arg
        assert "parseDateTimeBestEffort" not in query_arg
        assert mock_parse.call_args.kwargs["placeholders"]["last_synced_at"] == ast.Constant(
            value=datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
        )
        assert records == [{"id": 1, "name": "alice"}]

    def test_continuous_sync_wraps_string_partition_field(self):
        config = _make_config(partition_field="updated_at", partition_field_is_datetime_string=True)
        mock_result = MagicMock()
        mock_result.columns = ["id", "name"]
        mock_result.results = [(1, "alice")]

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={"table_name": "test_table", "last_synced_at": "2025-01-01T00:00:00Z", "extra": {}},
                )

        query_arg = mock_parse.call_args[0][0]
        assert "parseDateTimeBestEffort(toString(updated_at)) > {last_synced_at}" in query_arg

    @pytest.mark.parametrize(
        "source_config,expected_ids",
        [
            ({"linear_team_ids": ["team-1", "team-2"]}, ["team-1", "team-2"]),
            ({"linear_team_ids": [" team-1 ", "team-2"]}, ["team-1", "team-2"]),
            # Every one of these means "read everything": a malformed list must not apply even in part.
            ({"linear_team_ids": []}, None),
            ({}, None),
            (None, None),
            ({"linear_team_ids": "team-1"}, None),
            ({"linear_team_ids": ["team-1", 1]}, None),
            ({"linear_team_ids": ["team-1", " "]}, None),
            ({"linear_team_ids": ["x" * 300]}, None),
            ({"linear_team_ids": [f"team-{i}" for i in range(101)]}, None),
        ],
    )
    def test_scope_filter_comes_from_source_config(self, source_config, expected_ids):
        config = _make_config(scope_field="JSONExtractString(team, 'id')", scope_config_key="linear_team_ids")
        mock_result = MagicMock()
        mock_result.columns = []
        mock_result.results = []

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={
                        "table_name": "test_table",
                        "last_synced_at": "2025-01-01T00:00:00Z",
                        "extra": {},
                        "source_config": source_config,
                    },
                )

        query_arg = mock_parse.call_args[0][0]
        placeholders = mock_parse.call_args.kwargs["placeholders"]
        if expected_ids is None:
            assert "IN {scope_ids}" not in query_arg
            assert "scope_ids" not in placeholders
        else:
            assert "JSONExtractString(team, 'id') IN {scope_ids}" in query_arg
            assert placeholders["scope_ids"] == ast.Tuple(exprs=[ast.Constant(value=i) for i in expected_ids])

    def test_source_without_scope_ignores_scope_keys_in_config(self):
        config = _make_config()
        mock_result = MagicMock()
        mock_result.columns = []
        mock_result.results = []

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={
                        "table_name": "test_table",
                        "last_synced_at": "2025-01-01T00:00:00Z",
                        "extra": {},
                        "source_config": {"linear_team_ids": ["team-1"]},
                    },
                )

        assert "scope_ids" not in mock_parse.call_args[0][0]

    def test_first_sync_uses_lookback_window(self):
        config = _make_config(partition_field="time", first_sync_lookback_days=14)
        mock_result = MagicMock()
        mock_result.results = []
        mock_result.columns = []

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={"table_name": "test_table", "last_synced_at": None, "extra": {}},
                )

        query_arg = mock_parse.call_args[0][0]
        assert "time > now() - interval 14 day" in query_arg
        assert "parseDateTimeBestEffort" not in query_arg
        assert "placeholders" not in mock_parse.call_args.kwargs

    def test_first_sync_wraps_string_partition_field(self):
        config = _make_config(
            partition_field="time", partition_field_is_datetime_string=True, first_sync_lookback_days=14
        )
        mock_result = MagicMock()
        mock_result.results = []
        mock_result.columns = []

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result):
            with patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed") as mock_parse:
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={"table_name": "test_table", "last_synced_at": None, "extra": {}},
                )

        query_arg = mock_parse.call_args[0][0]
        assert "parseDateTimeBestEffort(toString(time)) > now() - interval 14 day" in query_arg

    @pytest.mark.parametrize(
        "table_name,expected_chain",
        [
            ("test_table", ["test_table"]),
            # A GitHub source keys its table on the repository name, so a hyphen reaches HogQL.
            ("github.owner_my-repo__issues", ["github", "owner_my-repo__issues"]),
            ("github.owner_my.repo__issues", ["github", "owner_my", "repo__issues"]),
        ],
    )
    def test_query_parses_for_any_table_name(self, table_name, expected_chain):
        config = _make_config()
        mock_result = MagicMock()
        mock_result.columns = []
        mock_result.results = []

        with patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result) as mock_execute:
            data_warehouse_record_fetcher(
                team=MagicMock(),
                config=config,
                context={"table_name": table_name, "last_synced_at": "2025-01-01T00:00:00Z", "extra": {}},
            )

        assert mock_execute.call_args.kwargs["query"].select_from.table.chain == expected_chain

    def test_logs_and_reraises_when_the_query_cannot_be_parsed(self):
        # A parse failure used to escape before the first log line, so a broken query looked like silence.
        config = _make_config()

        with (
            patch(f"{FETCHER_MODULE_PATH}.parse_select", side_effect=Exception("cannot parse")),
            patch(f"{FETCHER_MODULE_PATH}.logger") as mock_logger,
        ):
            with pytest.raises(Exception, match="cannot parse"):
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={"table_name": "test_table", "last_synced_at": None, "extra": {"team_id": 7}},
                )

        assert "Error querying new records" in mock_logger.exception.call_args[0][0]
        assert mock_logger.exception.call_args.kwargs["team_id"] == 7

    def test_reraises_on_query_error(self):
        # Must NOT swallow: silenced failures advance last_synced_at and permanently skip records.
        # Re-raising lets the activity's retry policy handle transient HogQL/ClickHouse failures.
        config = _make_config()

        with (
            patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", side_effect=Exception("query failed")),
            patch(f"{FETCHER_MODULE_PATH}.parse_select", return_value="parsed"),
        ):
            with pytest.raises(Exception, match="query failed"):
                data_warehouse_record_fetcher(
                    team=MagicMock(),
                    config=config,
                    context={"table_name": "test_table", "last_synced_at": "2025-01-01T00:00:00Z", "extra": {}},
                )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source_filters, expected_predicates",
    [
        ({}, 1),
        ({"filters": {"properties": [{"type": "hogql", "key": "id != '3'"}]}}, 2),
    ],
    ids=["hogql_filter_alone", "with_property_filters"],
)
def test_saved_filter_applies_before_the_limit_and_drops_malformed_rows(
    source_filters: dict[str, object], expected_predicates: int
) -> None:
    source = SignalFilterSourceDefinition.objects.create(
        source_product="test_product", source_type="test", adapter_kind="warehouse"
    )
    SignalFilterCatalogVersion.objects.create(
        source=source,
        version=1,
        bundle={
            "schema_version": 1,
            "fields": [
                {
                    "name": "label_names",
                    "type": "array<string>",
                    "description": "Names of the record's labels.",
                    "binding": {
                        "kind": "json_array_map",
                        "column": "labels",
                        "array_path": ["nodes"],
                        "value_path": ["name"],
                    },
                    "missing_value": "empty_array",
                    "malformed_value": "error",
                }
            ],
            "starter_expressions": [],
        },
    )
    database = MagicMock()
    database.get_table.return_value = MagicMock(
        fields={"id": StringDatabaseField(name="id"), "labels": StringDatabaseField(name="labels")}
    )
    mock_result = MagicMock()
    mock_result.columns = ["id", "description", "__signal_filter_malformed"]
    mock_result.results = [(1, "kept", 0), (2, "malformed labels", 1)]
    saved = {"expression": "NOT has(label_names, 'internal')", "catalog_version": 1}

    with (
        patch(f"{FETCHER_MODULE_PATH}.Database.create_for", return_value=database),
        patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result) as mock_execute,
    ):
        records = data_warehouse_record_fetcher(
            team=MagicMock(pk=1),
            config=_make_config(max_records=10),
            context={
                "table_name": "issues",
                "extra": {"source_type": "Linear", "schema_name": "issues"},
                "source_config": {"hogql_filter": saved, **source_filters},
            },
        )

    assert records == [{"id": 1, "description": "kept"}]
    query = mock_execute.call_args.kwargs["query"]
    assert isinstance(query.limit, ast.Constant) and query.limit.value == 10
    predicates = query.where.exprs[-expected_predicates:]
    assert isinstance(predicates[0], ast.Or)
    assert [predicate.to_hogql() for predicate in predicates[1:]] == [
        "ifNull(notEquals(signal_filter_source.id, '3'), 0)"
    ][: expected_predicates - 1]
    assert query.select[-1].alias == "__signal_filter_malformed"
    assert mock_execute.call_args.kwargs["context"].database is database


def test_source_filters_read_emitter_fields_and_columns_before_the_limit() -> None:
    database = MagicMock()
    database.get_table.return_value = MagicMock(
        fields={"id": StringDatabaseField(name="id"), "body": StringDatabaseField(name="body")}
    )
    mock_result = MagicMock()
    mock_result.columns = ["id", "summary"]
    mock_result.results = [(1, "kept")]

    with (
        patch(f"{FETCHER_MODULE_PATH}.Database.create_for", return_value=database),
        patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query", return_value=mock_result) as mock_execute,
    ):
        records = data_warehouse_record_fetcher(
            team=MagicMock(pk=1),
            config=_make_config(max_records=10, fields=("id", "JSONExtractString(body, 'summary') AS summary")),
            context={
                "table_name": "issues",
                "extra": {},
                "source_config": {
                    "filters": {
                        "properties": [
                            {"type": "data_warehouse", "key": "summary", "operator": "is_set"},
                            {"type": "hogql", "key": "id != '3'"},
                        ]
                    }
                },
            },
        )

    assert records == [{"id": 1, "summary": "kept"}]
    query = mock_execute.call_args.kwargs["query"]
    assert isinstance(query.limit, ast.Constant) and query.limit.value == 10
    assert query.where.exprs[-1].to_hogql() == (
        "ifNull(and(notEquals(JSONExtractString(signal_filter_source.body, 'summary'), NULL), "
        "notEquals(signal_filter_source.id, '3')), 0)"
    )
    assert mock_execute.call_args.kwargs["context"].database is database


@pytest.mark.parametrize(
    "source_config",
    [
        {"hogql_filter": "true"},
        {"filters": "true"},
        {"filters": {"properties": [{"type": "hogql", "key": "missing_column = 1"}]}},
        {"filters": {"properties": [{"type": "hogql", "key": "joined.id = 1"}]}},
    ],
    ids=["hogql_filter_shape", "filters_shape", "column_the_table_lacks", "join_on_the_table"],
)
def test_unreadable_saved_filter_stops_the_fetch(source_config: dict[str, object]) -> None:
    database = MagicMock()
    database.get_table.return_value = MagicMock(
        fields={
            "id": StringDatabaseField(name="id"),
            "joined": LazyJoin(resolver="persons", join_table="persons", from_field=["id"]),
        }
    )
    with (
        patch(f"{FETCHER_MODULE_PATH}.Database.create_for", return_value=database),
        patch(f"{FETCHER_MODULE_PATH}.execute_hogql_query") as mock_execute,
        pytest.raises(FilterValidationError),
    ):
        data_warehouse_record_fetcher(
            team=MagicMock(pk=1),
            config=_make_config(),
            context={"table_name": "issues", "extra": {}, "source_config": source_config},
        )
    mock_execute.assert_not_called()


class TestBuildEmitterOutputs:
    def test_filters_out_none_results(self):
        def selective_emitter(team_id, record):
            if record.get("valid"):
                return _make_output(source_id=str(record["id"]))
            return None

        records = [{"id": 1, "valid": True}, {"id": 2, "valid": False}, {"id": 3, "valid": True}]
        outputs, error_count = build_emitter_outputs(team_id=1, records=records, emitter=selective_emitter)

        assert [o.source_id for o in outputs] == ["1", "3"]
        assert error_count == 0

    def test_converts_datetime_values_in_extra_to_isoformat(self):
        dt = datetime(2025, 6, 15, 12, 30, 0, tzinfo=UTC)

        def emitter_with_datetime(team_id, record):
            return SignalEmitterOutput(
                source_product="test",
                source_type="test",
                source_id="1",
                description="test",
                weight=1.0,
                extra={"created_at": dt, "name": "keep_as_is"},
            )

        outputs, _ = build_emitter_outputs(team_id=1, records=[{"id": 1}], emitter=emitter_with_datetime)

        assert outputs[0].extra["created_at"] == "2025-06-15T12:30:00+00:00"
        assert outputs[0].extra["name"] == "keep_as_is"


class TestRunSignalPipelineEmitterFailures:
    # Pipeline must only fail when EVERY record raised — mixing skips (None) with errors
    # is a benign no-op batch, not a broken emitter.

    @pytest.mark.asyncio
    async def test_raises_only_when_every_record_errors(self):
        def always_raises(team_id, record):
            raise ValueError("boom")

        config = _make_config(emitter=always_raises)
        team = MagicMock(id=1)

        from temporalio.exceptions import ApplicationError

        with pytest.raises(ApplicationError, match="All 2 records failed emitter"):
            await run_signal_pipeline(team=team, config=config, records=[{"id": 1}, {"id": 2}], extra={})

    @pytest.mark.asyncio
    async def test_mixed_errors_and_none_does_not_raise(self):
        # Regression: previously this raised "All 2 records failed emitter" because the pipeline
        # checked `not outputs and error_count > 0` instead of `error_count == len(records)`.
        def mixed_emitter(team_id, record):
            if record["id"] == 1:
                raise ValueError("malformed record")
            return None  # benign skip

        config = _make_config(emitter=mixed_emitter)
        team = MagicMock(id=1)

        result = await run_signal_pipeline(team=team, config=config, records=[{"id": 1}, {"id": 2}], extra={})

        assert result == {"status": "success", "reason": "no_actionable_records", "signals_emitted": 0}

    @pytest.mark.asyncio
    async def test_all_skipped_does_not_raise(self):
        config = _make_config(emitter=lambda team_id, record: None)
        team = MagicMock(id=1)

        result = await run_signal_pipeline(team=team, config=config, records=[{"id": 1}, {"id": 2}], extra={})

        assert result == {"status": "success", "reason": "no_actionable_records", "signals_emitted": 0}


@pytest.mark.asyncio
async def test_batch_admission_overlaps_checks_with_bounded_concurrency() -> None:
    outputs = [replace(_make_output(source_id=str(i)), signal_id=str(i)) for i in range(4)]
    release = asyncio.Event()
    two_started = asyncio.Event()
    started: list[str] = []
    active = 0
    peak_active = 0

    async def admit(*, team: Team, signal_id: str, billing_exempt: bool) -> None:
        nonlocal active, peak_active
        started.append(signal_id)
        active += 1
        peak_active = max(peak_active, active)
        if len(started) == 2:
            two_started.set()
        try:
            await release.wait()
            if signal_id == "1":
                raise TrialRefused("daily_limit_reached")
        finally:
            active -= 1

    with (
        patch(f"{PIPELINE_MODULE_PATH}.EMIT_CONCURRENCY_LIMIT", 2),
        patch(f"{PIPELINE_MODULE_PATH}.database_sync_to_async_pool", return_value=admit),
        patch(f"{PIPELINE_MODULE_PATH}.capture_pipeline_stage") as capture,
    ):
        pending = asyncio.create_task(filter_admitted(MagicMock(), MagicMock(), outputs))
        try:
            await asyncio.wait_for(two_started.wait(), timeout=1)
            await asyncio.sleep(0)  # Let the remaining checks attempt admission while both slots are occupied.
            assert started == ["0", "1"]
        finally:
            release.set()
            result = await pending

    assert peak_active == 2
    assert result == [outputs[0], outputs[2], outputs[3]]
    capture.assert_called_once()


@pytest.mark.django_db(transaction=True)
class TestEmissionRetryIdentity:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("actionable", [True, False])
    async def test_conversations_does_not_hide_messages_arriving_after_fetch(
        self, team: Team, actionable: bool
    ) -> None:
        module = "products.signals.backend.emission.conversations_coordinator"
        snapshot_at = datetime(2026, 1, 10, 12, tzinfo=UTC)
        with (
            time_machine.travel(snapshot_at, tick=False) as clock,
            patch("products.conversations.backend.events.capture_internal"),
        ):
            ticket = await database_sync_to_async(Ticket.objects.create_with_number)(
                team=team, widget_session_id="snapshot-test", distinct_id="test-user", channel_source="widget"
            )
            await Comment.objects.acreate(
                team=team, scope="conversations_ticket", item_id=str(ticket.id), content="Export does not finish"
            )
            await Ticket.objects.filter(id=ticket.id).aupdate(
                created_at=snapshot_at - timedelta(days=2), last_message_at=snapshot_at - timedelta(hours=2)
            )
            config = CONVERSATIONS_TICKETS_CONFIG

            def fetch_then_receive_message(team, config, context):
                records = CONVERSATIONS_TICKETS_CONFIG.record_fetcher(team, config, context)
                # A message can arrive even before the fetcher returns control to the pipeline.
                clock.shift(timedelta(seconds=30))
                Comment.objects.create(
                    team=team, scope="conversations_ticket", item_id=str(ticket.id), content="A new detail"
                )
                Ticket.objects.filter(id=ticket.id).update(last_message_at=timezone.now())
                clock.shift(timedelta(seconds=30))
                return records

            async def decide(**kwargs):
                clock.shift(timedelta(minutes=5))
                return kwargs["outputs"] if actionable else []

            with (
                patch(f"{module}.Heartbeater"),
                patch(
                    f"{module}.get_signal_config",
                    return_value=config.model_copy(update={"record_fetcher": fetch_then_receive_message}),
                ),
                patch(f"{module}.afetch_source_config", AsyncMock(return_value={})),
                patch("products.signals.backend.quota.is_team_signals_quota_limited", return_value=False),
                patch("posthoganalytics.feature_enabled", return_value=False),
                patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock),
                patch(f"{PIPELINE_MODULE_PATH}.filter_actionable", side_effect=decide),
                patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
            ):
                result = await emit_conversations_signals_activity(EmitConversationsSignalsInputs(team_id=team.id))
            assert result["signals_emitted"] == int(actionable)
            processed = await SignalEmissionRecord.objects.aget(team=team, source_id=str(ticket.id))
            assert processed.emitted_at == snapshot_at
            fetch = database_sync_to_async(config.record_fetcher)
            assert await fetch(team, config, {}) == []  # The existing 24-hour resnapshot floor still applies.
            clock.move_to(snapshot_at + timedelta(hours=24, minutes=1))
            records = await fetch(team, config, {})
            assert [record["id"] for record in records] == [ticket.id]
            assert ("customer", "A new detail") in records[0]["messages"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", ["billing", "daily"])
    async def test_conversations_defer_refused_tickets_and_allow_later_snapshots(self, team: Team, limit: str) -> None:
        with patch("products.conversations.backend.events.capture_internal"):
            ticket = await database_sync_to_async(Ticket.objects.create_with_number)(
                team=team, widget_session_id="admission-test", distinct_id="test-user", channel_source="widget"
            )
            await Comment.objects.acreate(
                team=team, scope="conversations_ticket", item_id=str(ticket.id), content="Export does not finish"
            )
        await Ticket.objects.filter(id=ticket.id).aupdate(
            created_at=timezone.now() - timedelta(days=2), last_message_at=timezone.now() - timedelta(hours=2)
        )
        config = CONVERSATIONS_TICKETS_CONFIG
        fetch = database_sync_to_async(config.record_fetcher)
        with (
            patch(
                "products.signals.backend.quota.is_team_signals_quota_limited", return_value=limit == "billing"
            ) as quota,
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *a, **kw: key == "self-driving-quota-enforcement",
            ),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(
                f"{PIPELINE_MODULE_PATH}.filter_actionable", side_effect=lambda **kwargs: kwargs["outputs"]
            ) as filter_records,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
        ):
            if limit == "daily":
                await SignalTeamConfig.objects.aupdate_or_create(team=team, defaults={"max_reports_per_day": 1})
                await SignalReport.objects.acreate(team=team, first_visible_at=timezone.now())

            records = await fetch(team, config, {})
            result = await run_signal_pipeline(team=team, config=config, records=records, extra={})
            assert result["signals_emitted"] == 0
            assert not await SignalEmissionRecord.objects.filter(team=team).aexists()
            emit.assert_not_awaited()
            assert filter_records.call_args.kwargs["outputs"] == []

            quota.return_value = False
            await SignalReport.objects.filter(team=team).adelete()
            records = await fetch(team, config, {})
            assert [record["id"] for record in records] == [ticket.id]
            emit.side_effect = RuntimeError("dispatch unavailable")
            with pytest.raises(RuntimeError, match="All 1 signal emissions failed"):
                await run_signal_pipeline(team=team, config=config, records=records, extra={})
            first_signal_id = emit.call_args.kwargs["signal_id"]
            assert not await SignalEmissionRecord.objects.filter(team=team).aexists()
            quota.return_value = limit == "billing"
            if limit == "daily":
                await SignalReport.objects.acreate(team=team, first_visible_at=timezone.now())
            emit.side_effect = None
            records = await fetch(team, config, {})
            result = await run_signal_pipeline(team=team, config=config, records=records, extra={})
            assert result["signals_emitted"] == 1
            assert emit.call_args.kwargs["signal_id"] == first_signal_id
            assert await fetch(team, config, {}) == []

            quota.return_value = False
            await SignalReport.objects.filter(team=team).adelete()
            await SignalEmissionRecord.objects.filter(team=team).aupdate(
                emitted_at=timezone.now() - timedelta(hours=30)
            )
            await Ticket.objects.filter(id=ticket.id).aupdate(last_message_at=timezone.now() - timedelta(minutes=90))
            records = await fetch(team, config, {})
            result = await run_signal_pipeline(team=team, config=config, records=records, extra={})
            assert result["signals_emitted"] == 1
            assert emit.call_args.kwargs["signal_id"] != first_signal_id
            assert await fetch(team, config, {}) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", ["billing", "daily"])
    async def test_pipeline_refuses_new_records_but_retries_admitted_records(self, team, limit: str):
        config = _make_config(record_processed_outputs=True)
        with (
            patch("products.signals.backend.quota.is_team_signals_quota_limited", return_value=False) as quota,
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *a, **kw: key == "self-driving-quota-enforcement",
            ),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
            patch(f"{PIPELINE_MODULE_PATH}._create_message", new_callable=AsyncMock) as provider,
        ):
            emit.side_effect = RuntimeError("dispatch unavailable")
            with pytest.raises(RuntimeError, match="All 1 signal emissions failed"):
                await run_signal_pipeline(team=team, config=config, records=[{"id": "accepted"}], extra={})
            accepted_id = emit.call_args.kwargs["signal_id"]
            if limit == "billing":
                quota.return_value = True
            else:
                await SignalTeamConfig.objects.aupdate_or_create(team=team, defaults={"max_reports_per_day": 1})
                await SignalReport.objects.acreate(
                    team=team, status=SignalReport.Status.READY, first_visible_at=timezone.now()
                )
            emit.side_effect = None
            emit.reset_mock()
            result = await run_signal_pipeline(
                team=team, config=config, records=[{"id": "accepted"}, {"id": "fresh"}], extra={}
            )
        assert result["signals_emitted"] == 1
        emit.assert_awaited_once()
        assert emit.call_args.kwargs["signal_id"] == accepted_id
        provider.assert_not_awaited()
        assert await database_sync_to_async(lambda: SignalSpend.objects.for_team(team.id).count())() == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_processed_outputs", [False, True])
    @pytest.mark.parametrize("record_count", [1, 2])
    async def test_retry_repairs_ledger_for_finalized_signal(
        self, team: Team, record_processed_outputs: bool, record_count: int
    ) -> None:
        output = replace(_make_output(source_id="record-1"), idempotency_key="record-1")
        signal_id = signal_id_for(
            team_id=team.id,
            source_product=output.source_product,
            source_type=output.source_type,
            idempotency_key="record-1",
        )
        await database_sync_to_async(
            lambda: SignalSpend.objects.for_team(team.id).create(
                team_id=team.id, signal_id=signal_id, kind=SignalSpend.Kind.AD_HOC, spend=1, finalized_at=timezone.now()
            )
        )()
        config = _make_config(emitter=lambda team_id, record: output, record_processed_outputs=record_processed_outputs)
        with patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit:
            for _ in range(2):
                result = await run_signal_pipeline(
                    team=team, config=config, records=[{"id": "record-1"}] * record_count, extra={}
                )
                assert result["signals_emitted"] == 0
        emit.assert_not_awaited()
        assert await SignalEmissionRecord.objects.filter(team=team, source_id="record-1").acount() == int(
            record_processed_outputs
        )

    @pytest.mark.asyncio
    async def test_retry_skips_filtered_signal_after_sibling_dispatch_failure(self, team):
        checked = []

        async def filter_outputs(*, outputs, **kwargs):
            checked.append([output.source_id for output in outputs])
            for output in outputs:
                if output.source_id == "filtered":
                    await database_sync_to_async(
                        lambda output=output: (
                            SignalSpend.objects.for_team(team.id)
                            .filter(signal_id=output.signal_id, kind=SignalSpend.Kind.AD_HOC)
                            .update(spend=1)
                        )
                    )()
            return [output for output in outputs if output.source_id != "filtered"]

        with (
            patch(f"{PIPELINE_MODULE_PATH}.activity") as temporal_activity,
            patch(f"{PIPELINE_MODULE_PATH}.filter_actionable", side_effect=filter_outputs),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
        ):
            temporal_activity.in_activity.return_value = True
            temporal_activity.info.return_value.workflow_run_id = "import"
            temporal_activity.info.return_value.activity_id = "emit"
            records = [{"id": "filtered"}, {"id": "accepted"}]
            config = _make_config(actionability_prompt="Filter {description}")
            emit.side_effect = RuntimeError("dispatch failed")
            with pytest.raises(RuntimeError):
                await run_signal_pipeline(team=team, config=config, records=records, extra={})
            filtered = await database_sync_to_async(lambda: SignalSpend.objects.for_team(team.id).get(spend=1))()
            assert filtered.finalized_at is not None
            emit.side_effect = None
            await run_signal_pipeline(team=team, config=config, records=records, extra={})
            assert checked == [["filtered", "accepted"], ["accepted"]]
            assert [call.kwargs["source_id"] for call in emit.call_args_list] == ["accepted", "accepted"]

    @pytest.mark.asyncio
    async def test_activity_retries_keep_signal_id_but_later_imports_do_not(self, team):
        config = _make_config(record_processed_outputs=False)
        with (
            patch(f"{PIPELINE_MODULE_PATH}.activity") as temporal_activity,
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
        ):
            temporal_activity.in_activity.return_value = True
            info = temporal_activity.info.return_value
            info.workflow_run_id = "first-import"
            info.activity_id = "emit-1"
            emit.side_effect = RuntimeError("dispatch failed")
            with pytest.raises(RuntimeError, match="All 1 signal emissions failed"):
                await run_signal_pipeline(team=team, config=config, records=[{"id": "record-1"}], extra={})
            first = emit.call_args.kwargs["signal_id"]
            emit.side_effect = None
            info.attempt = 2
            await run_signal_pipeline(team=team, config=config, records=[{"id": "record-1"}], extra={})
            assert emit.call_args.kwargs["signal_id"] == first
            info.workflow_run_id = "next-import"
            await run_signal_pipeline(team=team, config=config, records=[{"id": "record-1"}], extra={})
            assert emit.call_args.kwargs["signal_id"] != first

    @pytest.mark.asyncio
    async def test_material_versions_dedupe_across_imports(self, team):
        def emitter(team_id, record):
            return replace(_make_output(source_id=record["id"]), idempotency_key=f"{record['id']}:{record['version']}")

        config = _make_config(emitter=emitter, sync_with_source=True)
        with (
            patch(f"{PIPELINE_MODULE_PATH}.activity") as temporal_activity,
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(f"{PIPELINE_MODULE_PATH}.fetch_source_signal_matches", return_value={}),
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
        ):
            temporal_activity.in_activity.return_value = True
            temporal_activity.info.return_value.workflow_run_id = "first-import"
            temporal_activity.info.return_value.activity_id = "emit-1"
            await run_signal_pipeline(team=team, config=config, records=[{"id": "record-1", "version": "v1"}], extra={})
            first = emit.call_args.kwargs
            temporal_activity.info.return_value.workflow_run_id = "next-import"
            await run_signal_pipeline(team=team, config=config, records=[{"id": "record-1", "version": "v1"}], extra={})
            repeated = emit.call_args.kwargs
            await run_signal_pipeline(team=team, config=config, records=[{"id": "record-1", "version": "v2"}], extra={})
            changed = emit.call_args.kwargs

        assert repeated["signal_id"] == first["signal_id"]
        assert repeated["idempotency_key"] == first["idempotency_key"] == "record-1:v1"
        assert changed["signal_id"] != first["signal_id"]
        assert changed["idempotency_key"] == "record-1:v2"
        assert changed["sync_with_source"] is True


class TestCheckActionability:
    @pytest.mark.asyncio
    async def test_provider_call_keeps_its_timeout(self):
        client = MagicMock()

        async def wait_forever(**kwargs):
            await asyncio.Event().wait()

        client.messages.create = AsyncMock(side_effect=wait_forever)
        with patch(f"{PIPELINE_MODULE_PATH}.LLM_CALL_TIMEOUT_SECONDS", 0.01):
            with pytest.raises(TimeoutError):
                await _create_message(client, team_id=1, signal_id=None, messages=[], extra_headers={})
        client.messages.create.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refusal", [QuotaLimitExceeded(), TrialRefused("spend_exhausted")])
    async def test_admission_refusal_does_not_retry_or_fail_open(self, refusal):
        client = MagicMock()
        client.messages.create = AsyncMock()
        with (
            patch("products.signals.backend.llm_spend.TrialLLMExecution.prepare", side_effect=refusal) as prepare,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture_exception") as capture,
        ):
            with pytest.raises(type(refusal)):
                await check_actionability(client, 1, _make_output(), "Check {description}")
        assert prepare.call_count == 1
        client.messages.create.assert_not_awaited()
        capture.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "llm_response,expected",
        [
            ("ACTIONABLE", True),
            ("NOT_ACTIONABLE", False),
            ("actionable", True),
            ("This is NOT_ACTIONABLE as it is just a billing question.", False),
        ],
    )
    async def test_classifies_based_on_llm_response(self, llm_response, expected):
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response(llm_response))

        output = _make_output(description="test ticket")
        is_actionable = await check_actionability(mock_client, 1, output, "Is this actionable? {description}")

        assert is_actionable is expected

    @pytest.mark.asyncio
    async def test_declared_context_fields_reach_an_unsteered_gate(self):
        # The gate decides before a signal exists, so anything it needs beyond the description has to
        # be threaded from the source config. Without this the GitHub gate can't see who filed an
        # issue, and a bot's dependency bump is indistinguishable from a maintainer's bug report.
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response("ACTIONABLE"))
        output = _make_output(extra={"author_login": "dependabot[bot]", "state": "open"})

        await check_actionability(mock_client, 1, output, "prompt {description}", context_fields=("author_login",))

        prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert '"author_login": "dependabot[bot]"' in prompt
        # Undeclared keys stay out, so a source widens its prompt only where it asked to.
        assert "state" not in prompt

    @pytest.mark.asyncio
    async def test_declared_context_field_without_a_value_is_omitted(self):
        # A rendered `"author_login": null` reads to the model as a fact about the author rather than
        # as an absent field, so an unknown author must leave the block out entirely.
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response("ACTIONABLE"))
        output = _make_output(extra={"author_login": None, "author_association": None})

        await check_actionability(
            mock_client, 1, output, "prompt {description}", context_fields=("author_login", "author_association")
        )

        prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert "<record_metadata>" not in prompt

    @pytest.mark.asyncio
    async def test_declared_context_survives_the_steered_metadata_cap(self):
        # A steered gate serializes all of `extra` and truncates it, so declared keys have to lead
        # the block. Ordered behind a record's labels they fall off the end and the gate goes blind.
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response("ACTIONABLE"))
        output = _make_output(extra={"labels": ["x" * 100] * 40, "author_login": "octocat"})

        await check_actionability(
            mock_client,
            1,
            output,
            "prompt {description}",
            include_record_metadata=True,
            context_fields=("author_login",),
        )

        prompt = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        assert '"author_login": "octocat"' in prompt

    @pytest.mark.asyncio
    async def test_assumes_actionable_after_retries_exhausted(self):
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(side_effect=Exception("API error"))

        with patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics"):
            is_actionable = await check_actionability(mock_client, 1, _make_output(), "prompt {description}")

        assert is_actionable is True
        assert mock_client.messages.create.call_count == LLM_MAX_ATTEMPTS

    @pytest.mark.asyncio
    async def test_returns_true_on_none_response_content(self):
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response(None))

        is_actionable = await check_actionability(mock_client, 1, _make_output(), "prompt {description}")

        assert is_actionable is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model,expected_output_config,trial",
        [
            ("claude-sonnet-5", {"effort": "medium"}, False),
            ("claude-sonnet-5-5", {"effort": "medium"}, False),
            ("claude-sonnet-4-5", None, False),
            ("claude-sonnet-5", {"effort": "medium"}, True),
        ],
    )
    async def test_pins_effort_only_on_adaptive_models(
        self, model: str, expected_output_config: dict[str, str] | None, trial: bool
    ) -> None:
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response("ACTIONABLE"))
        mock_client.with_options.return_value = mock_client

        with (
            patch(f"{PIPELINE_MODULE_PATH}.LLM_MODEL", model),
            patch(f"{PIPELINE_MODULE_PATH}.requires_trial_accounting", return_value=trial),
            patch("products.signals.backend.system_one_decision.requires_trial_accounting", return_value=trial),
            patch("products.signals.backend.llm_spend.TrialLLMExecution.prepare", return_value=None),
        ):
            await check_actionability(mock_client, 7, _make_output(), "Is this actionable? {description}")

        call_kwargs = mock_client.messages.create.call_args.kwargs
        assert call_kwargs["model"] == model
        assert call_kwargs.get("output_config") == expected_output_config

    @pytest.mark.asyncio
    @override_settings(AI_GATEWAY_URL="https://ai-gateway.example/v1", AI_GATEWAY_API_KEY="phs_test")
    async def test_labels_and_team_ride_on_properties_blob(self):
        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response("ACTIONABLE"))

        output = _make_output(source_id="42")
        with (
            patch(
                "products.signals.backend.system_one_decision.posthoganalytics.get_feature_flag",
                return_value="system-one-shadow",
            ),
            patch("products.signals.backend.system_one_decision.posthoganalytics.capture"),
            patch(
                "products.signals.backend.system_one_decision.decision_api.decide_when_available",
                return_value=DecisionResult(
                    model="jevk5-fp8-0.2",
                    answers={"actionable": NoulAnswer(probability=0.98)},
                    input_tokens=1000,
                ),
            ) as decide,
        ):
            await check_actionability(mock_client, 7, output, "Is this actionable? {description}")

        call_kwargs = mock_client.messages.create.call_args.kwargs
        assert call_kwargs["metadata"]["user_id"] == "team-7"
        headers = call_kwargs["extra_headers"]
        decision_request = decide.call_args.args[0]
        assert headers["X-PostHog-Trace-Id"] == decision_request.trace_id
        # The blob owns ai_product (no product route) and team_id (the customer team the usage
        # report attributes to), since the per-call blob replaces the client default.
        assert json.loads(headers["X-PostHog-Properties"]) == {
            "$ai_prompt_name": "signals-actionability-test_product-test",
            "ai_product": "signals_emission",
            "ai_stage": "actionability",
            "signals_decision_id": decision_request.trace_id,
            "source_id": output.source_id,
            "source_product": output.source_product,
            "source_type": output.source_type,
            "system_one_prompt_source": "bundled",
            "team_id": "7",
        }


class TestFilterActionable:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["actionability", "summarization"])
    @pytest.mark.parametrize("refusal", [QuotaLimitExceeded(), TrialRefused("spend_exhausted")])
    async def test_refused_records_leave_the_batch_without_provider_fallback(
        self, stage: str, refusal: Exception
    ) -> None:
        team = MagicMock(id=1)
        client = MagicMock()
        client.messages.create = AsyncMock()
        outputs = [_make_output(description="x" * 100)]
        with (
            patch(f"{PIPELINE_MODULE_PATH}.build_async_anthropic_client", return_value=client),
            patch("products.signals.backend.llm_spend.TrialLLMExecution.prepare", side_effect=refusal) as prepare,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture_exception") as capture,
            patch(f"{PIPELINE_MODULE_PATH}.logger.exception") as log_exception,
        ):
            if stage == "actionability":
                result = await filter_actionable(team, outputs, "Check {description}", extra={})
            else:
                result = await summarize_long_descriptions(team, outputs, "Summarize {description}", 10, extra={})
        assert result == []
        assert prepare.call_count == 1
        client.messages.create.assert_not_awaited()
        capture.assert_not_called()
        log_exception.assert_not_called()

    @pytest.mark.asyncio
    async def test_filters_non_actionable_outputs(self):
        outputs = [
            _make_output(source_id="1", description="actionable one"),
            _make_output(source_id="2", description="non-actionable two"),
            _make_output(source_id="3", description="actionable three"),
        ]
        team = MagicMock(id=1)

        mock_client = MagicMock()

        async def mock_create(*args, **kwargs):
            prompt = kwargs["messages"][0]["content"]
            return _make_llm_response("NOT_ACTIONABLE" if "non-actionable two" in prompt else "ACTIONABLE")

        mock_client.messages.create = mock_create

        with (
            patch(f"{PIPELINE_MODULE_PATH}.build_async_anthropic_client", return_value=mock_client),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            result = await filter_actionable(team, outputs, "prompt {description}", extra={})

        assert [o.source_id for o in result] == ["1", "3"]


class TestSummarizeDescription:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("refusal", [QuotaLimitExceeded(), TrialRefused("spend_exhausted")])
    async def test_admission_refusal_does_not_retry_or_truncate(self, refusal):
        client = MagicMock()
        client.messages.create = AsyncMock()
        with (
            patch("products.signals.backend.llm_spend.TrialLLMExecution.prepare", side_effect=refusal) as prepare,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture_exception") as capture,
        ):
            with pytest.raises(type(refusal)):
                await _summarize_description(client, 1, _make_output(), "Summarize {description}", 10)
        assert prepare.call_count == 1
        client.messages.create.assert_not_awaited()
        capture.assert_not_called()

    PROMPT = "Summarize this: {description}"
    THRESHOLD = 200

    def _mock_client(self, responses: Sequence[str | None]) -> MagicMock:
        client = MagicMock()
        client.messages.create = AsyncMock(side_effect=[_make_llm_response(r) for r in responses])
        return client

    @pytest.mark.asyncio
    async def test_returns_summary_when_under_threshold(self):
        client = self._mock_client(["Short summary."])
        output = _make_output(description="x" * 500)

        result = await _summarize_description(client, 1, output, self.PROMPT, self.THRESHOLD)

        assert result.description == "Short summary."

    @pytest.mark.asyncio
    async def test_retries_when_first_summary_too_long(self):
        client = self._mock_client(["a" * 300, "Concise."])
        output = _make_output(description="x" * 500)

        with patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics"):
            result = await _summarize_description(client, 1, output, self.PROMPT, self.THRESHOLD)

        assert result.description == "Concise."

    @pytest.mark.asyncio
    async def test_truncates_after_all_attempts_exhausted(self):
        client = self._mock_client(["a" * 300] * LLM_MAX_ATTEMPTS)
        original = "x" * 500
        output = _make_output(description=original)

        with patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics"):
            result = await _summarize_description(client, 1, output, self.PROMPT, self.THRESHOLD)

        assert result.description == original[: self.THRESHOLD]

    @pytest.mark.asyncio
    async def test_preserves_other_output_fields(self):
        client = self._mock_client(["Short summary."])
        output = SignalEmitterOutput(
            source_product="github",
            source_type="issue",
            source_id="42",
            description="x" * 500,
            weight=0.8,
            extra={"html_url": "https://example.com"},
        )

        result = await _summarize_description(client, 1, output, self.PROMPT, self.THRESHOLD)

        assert result.source_product == "github"
        assert result.source_type == "issue"
        assert result.source_id == "42"
        assert result.weight == 0.8
        assert result.extra == {"html_url": "https://example.com"}

    @pytest.mark.asyncio
    async def test_passes_team_attribution_headers(self):
        client = self._mock_client(["Short summary."])
        output = _make_output(description="x" * 500)

        await _summarize_description(client, 42, output, self.PROMPT, self.THRESHOLD)

        call_kwargs = client.messages.create.call_args.kwargs
        assert call_kwargs["metadata"]["user_id"] == "team-42"
        assert json.loads(call_kwargs["extra_headers"]["X-PostHog-Properties"]) == {
            "ai_product": "signals_emission",
            "ai_stage": "summarization",
            "source_id": output.source_id,
            "source_product": output.source_product,
            "source_type": output.source_type,
            "team_id": "42",
        }


class TestSummarizeLongDescriptions:
    PROMPT = "Summarize: {description}"
    THRESHOLD = 100

    @pytest.mark.asyncio
    async def test_only_summarizes_descriptions_above_threshold(self):
        short = _make_output(source_id="1", description="short")
        long = _make_output(source_id="2", description="x" * 200)
        team = MagicMock(id=1)

        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(return_value=_make_llm_response("Summarized."))

        with (
            patch(f"{PIPELINE_MODULE_PATH}.build_async_anthropic_client", return_value=mock_client),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            result = await summarize_long_descriptions(team, [short, long], self.PROMPT, self.THRESHOLD, extra={})

        assert result[0].description == "short"
        assert result[1].description == "Summarized."

    @pytest.mark.asyncio
    async def test_returns_unchanged_when_all_under_threshold(self):
        outputs = [_make_output(source_id="1", description="short"), _make_output(source_id="2", description="also")]
        team = MagicMock(id=1)

        result = await summarize_long_descriptions(team, outputs, self.PROMPT, self.THRESHOLD, extra={})

        assert result == outputs


class TestEmitSignals:
    @pytest.mark.asyncio
    async def test_passes_correct_args_to_emit_signal(self):
        output = replace(_make_output(source_id="42", description="bug report"), signal_id=str(uuid.uuid4()))
        team = MagicMock()

        with (
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as mock_emit,
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            count = await _emit_signals(team=team, organization=MagicMock(), outputs=[output], extra={})

        assert count == 1
        mock_emit.assert_called_once_with(
            team=team,
            source_product="test_product",
            source_type="test",
            source_id="42",
            description="bug report",
            weight=0.5,
            extra={},
            idempotency_key=None,
            signal_id=output.signal_id,
            sync_with_source=False,
            source_match_signal_id=None,
            source_match_report_id=None,
        )

    @pytest.mark.asyncio
    async def test_passes_source_sync_to_emit_signal(self):
        output = replace(
            _make_output(source_id="42", description="updated bug report"),
            signal_id=str(uuid.uuid4()),
            idempotency_key="42:material-version",
        )

        with (
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            await _emit_signals(
                team=MagicMock(),
                organization=MagicMock(),
                outputs=[output],
                extra={},
                sync_with_source=True,
            )

        assert emit.call_args.kwargs["idempotency_key"] == "42:material-version"
        assert emit.call_args.kwargs["sync_with_source"] is True

    @pytest.mark.asyncio
    async def test_continues_on_individual_emit_failure(self):
        outputs = [_make_output(source_id="1"), _make_output(source_id="2"), _make_output(source_id="3")]
        call_count = 0

        async def mock_emit(**kwargs):
            nonlocal call_count
            call_count += 1
            if kwargs["source_id"] == "2":
                raise Exception("emit failed")

        with (
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", side_effect=mock_emit),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture") as capture,
        ):
            count = await _emit_signals(team=MagicMock(), organization=MagicMock(), outputs=outputs, extra={})

        # Records dropped here are never retried, so the loss has to be measurable, not log-only.
        capture.assert_called_once()
        assert capture.call_args.kwargs["event"] == "signal_data_source_emit_failed"
        assert capture.call_args.kwargs["properties"]["source_id"] == "2"
        assert capture.call_args.kwargs["properties"]["error_type"] == "Exception"
        assert count == 2
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_emits_without_extra_when_payload_exceeds_limit(self):
        oversized_extra = {"data": "x" * (TEMPORAL_PAYLOAD_MAX_BYTES + 1)}
        output = SignalEmitterOutput(
            source_product="test_product",
            source_type="test",
            source_id="1",
            description="small",
            weight=0.5,
            extra=oversized_extra,
        )

        with (
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as mock_emit,
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            count = await _emit_signals(team=MagicMock(), organization=MagicMock(), outputs=[output], extra={})

        assert count == 1
        mock_emit.assert_called_once()
        assert mock_emit.call_args.kwargs["extra"] == {}

    @pytest.mark.asyncio
    async def test_fails_when_payload_exceeds_limit_even_without_extra(self):
        huge_description = "x" * (TEMPORAL_PAYLOAD_MAX_BYTES + 1)
        output = _make_output(source_id="1", description=huge_description)

        with (
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as mock_emit,
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            with pytest.raises(RuntimeError, match="All 1 signal emissions failed"):
                await _emit_signals(team=MagicMock(), organization=MagicMock(), outputs=[output], extra={})

        mock_emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_raises_when_all_emissions_fail(self):
        outputs = [_make_output(source_id="1"), _make_output(source_id="2")]

        with (
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", side_effect=Exception("boom")),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            with pytest.raises(RuntimeError, match="All 2 signal emissions failed"):
                await _emit_signals(team=MagicMock(), organization=MagicMock(), outputs=outputs, extra={})


@pytest.mark.django_db(transaction=True)
class TestExistingSourceOnlyOutputs:
    def test_closed_report_lookup_batches_reports_links_and_dismissals(self, team):
        resolved = SignalReport.objects.create(team=team, status=SignalReport.Status.RESOLVED)
        fixed_dismissal = SignalReport.objects.create(team=team, status=SignalReport.Status.SUPPRESSED)
        SignalReportArtefact.objects.create(
            team=team,
            report=fixed_dismissal,
            type=SignalReportArtefact.ArtefactType.DISMISSAL,
            content=Dismissal(state="suppressed", reason="already_fixed").model_dump_json(),
        )

        merge_survivor = SignalReport.objects.create(team=team, status=SignalReport.Status.READY)
        merged_source = SignalReport.objects.create(team=team, status=SignalReport.Status.SUPPRESSED)
        SignalReportArtefact.objects.create(
            team=team,
            report=merged_source,
            type=SignalReportArtefact.ArtefactType.DISMISSAL,
            content=Dismissal(state="suppressed", reason="merged").model_dump_json(),
        )
        SignalReportArtefact.objects.create(
            team=team,
            report=merged_source,
            type=SignalReportArtefact.ArtefactType.REPORT_LINK,
            content=ReportLink(kind=ReportLinkKind.DUPLICATE_OF, report_id=str(merge_survivor.id)).model_dump_json(),
            link_target_id=merge_survivor.id,
        )

        recurrence_parent = SignalReport.objects.create(team=team, status=SignalReport.Status.RESOLVED)
        recurrence = SignalReport.objects.create(team=team, status=SignalReport.Status.READY)
        SignalReportArtefact.objects.create(
            team=team,
            report=recurrence,
            type=SignalReportArtefact.ArtefactType.REPORT_LINK,
            content=ReportLink(
                kind=ReportLinkKind.RECURRENCE_OF, report_id=str(recurrence_parent.id)
            ).model_dump_json(),
            link_target_id=recurrence_parent.id,
        )

        failed = SignalReport.objects.create(team=team, status=SignalReport.Status.FAILED)

        closed = _reports_closed_to_source_state(
            team.id,
            {
                str(resolved.id),
                str(fixed_dismissal.id),
                str(merged_source.id),
                str(recurrence_parent.id),
                str(failed.id),
            },
        )

        assert closed == {str(resolved.id), str(fixed_dismissal.id), str(failed.id)}

        direct_reports = SignalReport.objects.bulk_create(
            [SignalReport(team=team, status=SignalReport.Status.RESOLVED) for _ in range(20)]
        )
        with CaptureQueriesContext(connection) as one_report_queries:
            _reports_closed_to_source_state(team.id, {str(direct_reports[0].id)})
        with CaptureQueriesContext(connection) as many_report_queries:
            _reports_closed_to_source_state(team.id, {str(report.id) for report in direct_reports})

        assert len(many_report_queries) == len(one_report_queries)

    @pytest.mark.asyncio
    async def test_terminal_source_only_emits_when_it_already_has_a_report(self, team):
        config = _make_config(sync_with_source=True, actionability_prompt="Actionable? {description}")
        open_report = await SignalReport.objects.acreate(team=team, status=SignalReport.Status.READY)
        resolved_report = await SignalReport.objects.acreate(team=team, status=SignalReport.Status.RESOLVED)
        records: list[dict[str, Any]] = [
            {"id": "open", "state": "open"},
            {"id": "known-closed", "state": "closed", "existing_source_only": True},
            {"id": "new-closed", "state": "closed", "existing_source_only": True},
            {"id": "resolved-closed", "state": "closed", "existing_source_only": True},
        ]
        with (
            patch(
                f"{PIPELINE_MODULE_PATH}.fetch_source_signal_matches",
                return_value={
                    "known-closed": [MagicMock(signal_id="previous-signal", report_id=str(open_report.id))],
                    "resolved-closed": [MagicMock(signal_id="fixed-signal", report_id=str(resolved_report.id))],
                },
            ),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock) as emit,
            patch(
                f"{PIPELINE_MODULE_PATH}.filter_actionable",
                new_callable=AsyncMock,
                side_effect=lambda **kwargs: kwargs["outputs"],
            ) as filter_actionable,
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture") as capture,
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
        ):
            result = await run_signal_pipeline(team=team, config=config, records=records, extra={})

        assert result["signals_emitted"] == 2
        assert {call.kwargs["source_id"] for call in emit.await_args_list} == {"open", "known-closed"}
        known_call = next(call for call in emit.await_args_list if call.kwargs["source_id"] == "known-closed")
        assert known_call.kwargs["source_match_signal_id"] == "previous-signal"
        assert known_call.kwargs["source_match_report_id"] == str(open_report.id)
        assert filter_actionable.await_args is not None
        assert [output.source_id for output in filter_actionable.await_args.kwargs["outputs"]] == ["open"]
        filtered = [call for call in capture.call_args_list if call.kwargs["event"] == "signal_data_source_filtered"]
        assert [
            (call.kwargs["properties"]["source_id"], call.kwargs["properties"]["filter_reason"]) for call in filtered
        ] == [
            ("new-closed", "source_state_without_report"),
            ("resolved-closed", "source_state_on_closed_report"),
        ]


@pytest.mark.django_db(transaction=True)
class TestPipelineStageTelemetry:
    @pytest.mark.asyncio
    async def test_captures_each_stage_per_signal(self, team):
        short_description = "short actionable bug"
        long_description = "x" * 500
        non_actionable_description = "billing question, not actionable"

        def emitter(team_id, record):
            return SignalEmitterOutput(
                source_product="zendesk",
                source_type="ticket",
                source_id=str(record["id"]),
                description=record["description"],
                weight=0.5,
                extra={},
            )

        config = _make_config(
            source_product="zendesk",
            source_type="ticket",
            emitter=emitter,
            summarization_prompt="Summarize: {description}",
            description_summarization_threshold_chars=100,
            actionability_prompt="Actionable? {description}",
        )

        records = [
            {"id": "ticket_short", "description": short_description},
            {"id": "ticket_long", "description": long_description},
            {"id": "ticket_filtered", "description": non_actionable_description},
        ]

        mock_llm_client = MagicMock()

        async def create(*args, **kwargs):
            messages = kwargs.get("messages") or []
            prompt_text = messages[0]["content"] if messages else ""
            if "Summarize" in prompt_text:
                return _make_llm_response("Summarized ticket body.")
            if "not actionable" in prompt_text:
                return _make_llm_response("NOT_ACTIONABLE")
            return _make_llm_response("ACTIONABLE")

        mock_llm_client.messages.create = create

        with (
            patch(f"{PIPELINE_MODULE_PATH}.build_async_anthropic_client", return_value=mock_llm_client),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock),
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture") as capture,
        ):
            await run_signal_pipeline(team=team, config=config, records=records, extra={})

        events_by_source_id: dict[str, list[str]] = {}
        for call in capture.call_args_list:
            kwargs = call.kwargs
            source_id = kwargs["properties"]["source_id"]
            events_by_source_id.setdefault(source_id, []).append(kwargs["event"])
            assert kwargs["distinct_id"] == str(team.uuid)
            assert kwargs["properties"]["source_product"] == "zendesk"
            assert kwargs["properties"]["source_type"] == "ticket"
            assert "project" in kwargs["groups"]

        assert events_by_source_id["ticket_short"] == ["signal_data_source_entered"]
        assert events_by_source_id["ticket_long"] == ["signal_data_source_entered", "signal_data_source_summarized"]
        assert events_by_source_id["ticket_filtered"] == [
            "signal_data_source_entered",
            "signal_data_source_filtered",
        ]
        (filtered_call,) = [
            call for call in capture.call_args_list if call.kwargs["event"] == "signal_data_source_filtered"
        ]
        assert filtered_call.kwargs["properties"]["filter_reason"] == "not_actionable"
        assert filtered_call.kwargs["properties"]["steering_applied"] is False


@pytest.mark.django_db(transaction=True)
class TestRunSignalPipelineSteering:
    @pytest.mark.asyncio
    async def test_source_config_steering_customizes_actionability_prompt(self, team):
        config = _make_config(actionability_prompt=ISSUE_ACTIONABILITY_PROMPT)
        records = [{"id": "chore_1", "description": "Bump lodash to 4.17.21"}]

        captured_prompts: list[str] = []

        async def create(*args, **kwargs):
            captured_prompts.append(kwargs["messages"][0]["content"])
            return _make_llm_response("NOT_ACTIONABLE")

        mock_llm_client = MagicMock()
        mock_llm_client.messages.create = create

        with (
            patch(f"{PIPELINE_MODULE_PATH}.build_async_anthropic_client", return_value=mock_llm_client),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock),
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture") as capture,
        ):
            result = await run_signal_pipeline(
                team=team,
                config=config,
                records=records,
                extra={},
                source_config={"steering": "Ignore issues labeled chore", "default_not_actionable": True},
            )

        assert result == {"status": "success", "reason": "no_actionable_records", "signals_emitted": 0}
        (prompt,) = captured_prompts
        assert "<team_preferences>" in prompt
        assert "Ignore issues labeled chore" in prompt
        assert "When in doubt, classify as NOT_ACTIONABLE" in prompt
        assert "Bump lodash to 4.17.21" in prompt
        # Steered gates also see the record's extra metadata, where emitters keep labels/state.
        assert "<record_metadata>" in prompt
        assert '"chore_1"' in prompt

        filtered_calls = [
            call for call in capture.call_args_list if call.kwargs["event"] == "signal_data_source_filtered"
        ]
        assert [
            (call.kwargs["properties"]["filter_reason"], call.kwargs["properties"]["steering_applied"])
            for call in filtered_calls
        ] == [("not_actionable", True)]

    @pytest.mark.asyncio
    async def test_without_source_config_prompt_is_unchanged(self, team):
        config = _make_config(actionability_prompt=ISSUE_ACTIONABILITY_PROMPT)
        records = [{"id": "issue_1", "description": "Export button broken"}]

        captured_prompts: list[str] = []

        async def create(*args, **kwargs):
            captured_prompts.append(kwargs["messages"][0]["content"])
            return _make_llm_response("ACTIONABLE")

        mock_llm_client = MagicMock()
        mock_llm_client.messages.create = create

        with (
            patch(f"{PIPELINE_MODULE_PATH}.build_async_anthropic_client", return_value=mock_llm_client),
            patch(f"{PIPELINE_MODULE_PATH}.activity.in_activity", return_value=False),
            patch(f"{PIPELINE_MODULE_PATH}.emit_signal", new_callable=AsyncMock),
            patch(f"{PIPELINE_MODULE_PATH}.posthoganalytics.capture"),
        ):
            await run_signal_pipeline(team=team, config=config, records=records, extra={})

        assert captured_prompts == [ISSUE_ACTIONABILITY_PROMPT.format(description="Export button broken")]


class TestEmitDataImportSignalsWorkflow:
    def test_parse_inputs(self):
        schema_id = str(uuid.uuid4())
        source_id = str(uuid.uuid4())
        raw = json.dumps(
            {
                "team_id": 1,
                "schema_id": schema_id,
                "source_id": source_id,
                "job_id": "job-123",
                "source_type": "Zendesk",
                "schema_name": "tickets",
                "last_synced_at": "2025-01-01T00:00:00Z",
            }
        )

        result = EmitDataImportSignalsWorkflow.parse_inputs([raw])

        assert result.team_id == 1
        assert str(result.schema_id) == schema_id
        assert result.source_type == "Zendesk"
        assert result.last_synced_at == "2025-01-01T00:00:00Z"

    @pytest.mark.asyncio
    async def test_executes_activity_with_inputs(self):
        schema_id = uuid.uuid4()
        source_id = uuid.uuid4()
        captured_inputs: dict[str, Any] = {}

        @activity.defn(name="emit_data_import_signals_activity")
        async def mock_activity(inputs: EmitSignalsActivityInputs) -> dict:
            captured_inputs["team_id"] = inputs.team_id
            captured_inputs["schema_id"] = inputs.schema_id
            captured_inputs["source_type"] = inputs.source_type
            return {"status": "success", "signals_emitted": 5}

        task_queue = str(uuid.uuid4())
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=task_queue,
                workflows=[EmitDataImportSignalsWorkflow],
                activities=[mock_activity],
                workflow_runner=temporalio.worker.UnsandboxedWorkflowRunner(),
            ):
                await env.client.execute_workflow(
                    EmitDataImportSignalsWorkflow.run,
                    EmitSignalsActivityInputs(
                        team_id=42,
                        schema_id=schema_id,
                        source_id=source_id,
                        job_id="job-abc",
                        source_type="Zendesk",
                        schema_name="tickets",
                        last_synced_at="2025-01-01T00:00:00Z",
                    ),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )

        assert captured_inputs["team_id"] == 42
        assert captured_inputs["schema_id"] == schema_id
        assert captured_inputs["source_type"] == "Zendesk"


class TestEmitActivityTableNameResolution:
    # Regression: HogQL exposes warehouse tables under keys built by
    # `get_data_warehouse_table_name` (e.g. `github.issues`), not under the raw
    # `DataWarehouseTable.name` storage form (e.g. `github_issues`). Passing the
    # storage name to the fetcher made every emit run fail with `Unknown table`.

    @pytest.mark.parametrize(
        "prefix,storage_name,expected_hogql_name",
        [
            (None, "github_issues", "github.issues"),
            ("", "github_issues", "github.issues"),
            ("website", "websitegithub_issues", "github.website.issues"),
            ("website_", "website_github_issues", "github.website.issues"),
        ],
    )
    @pytest.mark.asyncio
    async def test_passes_hogql_resolvable_table_name_to_fetcher(
        self, prefix: str | None, storage_name: str, expected_hogql_name: str
    ):
        from products.warehouse_sources.backend.facade.models import ExternalDataSource

        captured_context: dict[str, Any] = {}

        def capture_fetcher(team, config, context):
            captured_context.update(context)
            return []

        config = _make_config(record_fetcher=capture_fetcher)

        source = MagicMock(spec=ExternalDataSource)
        source.source_type = "GitHub"
        source.prefix = prefix
        source.access_method = ExternalDataSource.AccessMethod.WAREHOUSE
        table = MagicMock()
        table.name = storage_name
        schema = MagicMock()
        schema.table = table
        schema.source = source

        fetch_mock = AsyncMock(return_value=(schema, MagicMock(organization=MagicMock(usage={}))))

        with (
            patch(f"{ACTIVITY_MODULE_PATH}.Heartbeater"),
            patch(f"{ACTIVITY_MODULE_PATH}.get_signal_config", return_value=config),
            patch(f"{ACTIVITY_MODULE_PATH}._fetch_schema_and_team", fetch_mock),
            patch("products.signals.backend.emission.fetch_window.pending_window", return_value=None),
            patch(f"{ACTIVITY_MODULE_PATH}.afetch_source_config", AsyncMock(return_value={})),
            patch(f"{ACTIVITY_MODULE_PATH}.run_signal_pipeline", new_callable=AsyncMock) as run_mock,
        ):
            run_mock.return_value = {"status": "success", "signals_emitted": 0}
            await emit_data_import_signals_activity(
                EmitSignalsActivityInputs(
                    team_id=1,
                    schema_id=uuid.uuid4(),
                    source_id=uuid.uuid4(),
                    job_id="job-x",
                    source_type="GitHub",
                    schema_name="issues",
                    last_synced_at=None,
                )
            )

        assert captured_context["table_name"] == expected_hogql_name


class TestEmitActivitySourceConfigThreading:
    @pytest.mark.asyncio
    async def test_passes_team_source_config_to_pipeline(self):
        captured_context: dict[str, Any] = {}

        def capture_fetcher(team, config, context):
            captured_context.update(context)
            return []

        config = _make_config(record_fetcher=capture_fetcher)
        team = MagicMock(id=7, organization=MagicMock(usage={}))
        schema = MagicMock()
        schema.table.name = "test_table"

        with (
            patch(f"{ACTIVITY_MODULE_PATH}.Heartbeater"),
            patch(f"{ACTIVITY_MODULE_PATH}.get_signal_config", return_value=config),
            patch(f"{ACTIVITY_MODULE_PATH}._fetch_schema_and_team", AsyncMock(return_value=(schema, team))),
            patch("products.signals.backend.emission.fetch_window.pending_window", return_value=None),
            patch(f"{ACTIVITY_MODULE_PATH}.get_data_warehouse_table_name", return_value="test.table"),
            patch(
                f"{ACTIVITY_MODULE_PATH}.afetch_source_config",
                AsyncMock(return_value={"steering": "skip chores"}),
            ) as fetch_mock,
            patch(f"{ACTIVITY_MODULE_PATH}.run_signal_pipeline", new_callable=AsyncMock) as run_mock,
        ):
            run_mock.return_value = {"status": "success", "signals_emitted": 0}
            await emit_data_import_signals_activity(
                EmitSignalsActivityInputs(
                    team_id=7,
                    schema_id=uuid.uuid4(),
                    source_id=uuid.uuid4(),
                    job_id="job-x",
                    source_type="GitHub",
                    schema_name="issues",
                    last_synced_at=None,
                )
            )

        fetch_mock.assert_awaited_once_with(team.id, config.source_product, config.source_type)
        assert run_mock.call_args.kwargs["source_config"] == {"steering": "skip chores"}
        # The scope filter reads the blob from this context, so the handoff needs its own assertion.
        assert captured_context["source_config"] == {"steering": "skip chores"}
