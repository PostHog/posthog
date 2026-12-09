import json
import hashlib

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    also_test_with_materialized_columns,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest import mock
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from parameterized import parameterized
from rest_framework import status

from posthog.schema import (
    CachedEventsQueryResponse,
    CachedHogQLQueryResponse,
    EventPropertyFilter,
    EventsQuery,
    HogLanguage,
    HogQLAutocomplete,
    HogQLPropertyFilter,
    HogQLQuery,
    HogQLQueryResponse,
    PersonPropertyFilter,
    PropertyOperator,
    QueryScanAnalysis,
    QueryScanFindingKind,
    QueryStatus,
)

from posthog.hogql.constants import LimitContext
from posthog.hogql.database.database import (
    NO_PRODUCT_ACCESS_LABEL_VALUE,
    PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX,
    SHARED_LINK_QUERY_STATUS_LABEL_PREFIX,
)

from posthog.api.query import (
    CONCURRENCY_LIMIT_RETRY_AFTER_SECONDS,
    CONCURRENCY_LIMIT_USER_MESSAGE,
    MANAGED_WAREHOUSE_QUERY_UNAVAILABLE_CODE,
    MANAGED_WAREHOUSE_QUERY_UNAVAILABLE_MESSAGE,
    set_query_id_on_span,
)
from posthog.api.services.query import process_query_dict, process_query_model
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.execute_async import QueryStatusManager, execute_process_query, get_query_status
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import Product, QueryTags
from posthog.constants import AvailableFeature
from posthog.errors import InternalCHQueryError
from posthog.event_usage import EventSource
from posthog.exceptions import APIQueriesBudgetExceeded, ClickHouseQueryTimeOut, ClickHouseUDFTimeOut
from posthog.llm.completions import OpenAICompletion
from posthog.models import OrganizationMembership, PersonalAPIKey
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.utils import UUIDT, generate_random_token_personal, hash_key_value
from posthog.query_scan.findings import FindingCause, build_warning
from posthog.query_scan.flag import QueryScanFlag, QueryScanMode
from posthog.query_scan.test.slots import stored_slot

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.event_definitions.backend.models.property_definition import PropertyDefinition, PropertyType
from products.experiments.backend.facade.warehouse_native_access import WAREHOUSE_NATIVE_QUERY_STATUS_LABEL_PREFIX
from products.managed_warehouse.backend.facade.query_labels import (
    MANAGED_TRINO_RAW_QUERY_STATUS_LABEL,
    MANAGED_WAREHOUSE_QUERY_STATUS_LABEL_PREFIX,
)
from products.product_analytics.backend.facade.models import Insight, InsightVariable
from products.warehouse_sources.backend.facade.models import MANAGED_WAREHOUSE_SOURCE_PREFIX, ExternalDataSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class TestQueryTraceCorrelation(SimpleTestCase):
    @parameterized.expand(
        [
            ("01234567-89ab-4def-8123-456789abcdef", True),
            ("0123456789ab4def8123456789abcdef", True),
            ("person@example.com", False),
            ("", False),
            ("01234567-89ab-4def-8123-456789abcdef\n", False),
        ]
    )
    def test_query_trace_correlation_excludes_free_text(self, query_id: str, expected: bool) -> None:
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        with provider.get_tracer(__name__).start_as_current_span("query") as span:
            set_query_id_on_span(span, query_id)
        assert isinstance(span, ReadableSpan)
        self.assertEqual(dict(span.attributes or {}), {"query.client_query_id": query_id} if expected else {})


class TestQuery(ClickhouseTestMixin, APIBaseTest):
    ENDPOINT = "query"

    @patch("posthog.api.query.report_user_or_team_action")
    @patch("posthog.api.query.process_query_model")
    def test_query_response_identity_matches_query_analytics(self, mock_process_query_model, mock_report_action):
        request_id = "01234567-89ab-4def-8123-456789abcdef"
        client_query_id = "11111111-1111-4111-8111-111111111111"
        mock_process_query_model.return_value = {"results": [[1]]}

        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {"kind": "HogQLQuery", "query": "select 1"},
                "client_query_id": client_query_id,
            },
            HTTP_X_REQUEST_ID=request_id,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"results": [[1]]})
        self.assertEqual(response["X-Request-ID"], request_id)
        self.assertIn(f'request_id;desc="{request_id}"', response["Server-Timing"])
        self.assertEqual(mock_process_query_model.call_args.kwargs["analytics_props"]["http_request_id"], request_id)
        self.assertEqual(mock_report_action.call_args.args[0], "query api response")
        self.assertEqual(mock_report_action.call_args.args[1]["client_query_id"], client_query_id)
        self.assertEqual(mock_report_action.call_args.kwargs["analytics_props"]["http_request_id"], request_id)

    @parameterized.expand(
        [
            ("ascii", "abc"),
            ("utf8_digest", "99937"),
            ("trailing_nul_digest", "25"),
            ("utf8_trailing_nul_digest", "19130574"),
            ("empty", ""),
            ("unicode", "ünïcødé-😀"),
            ("nul", "a\0b"),
            ("long", "a" * 1000),
        ]
    )
    def test_hogql_sha1_results_are_json_safe_and_cached(self, _name: str, value: str) -> None:
        query = HogQLQuery(
            query="""
                SELECT sha1({value}), [sha1({value})], tuple(sha1({value}), 'plain text'),
                    map('digest', sha1({value})), map(sha1({value}), 'digest'),
                    length(sha1({value})), sha1(NULL), sha1(toNullableString({value})),
                    toTypeName(sha1({value})),
                    accurateCast('abc', 'FixedString(3)'), accurateCast('abc', 'FixedString(20)')
            """,
            values={"value": value},
        )
        digest = hashlib.sha1(value.encode()).hexdigest()
        expected = [
            [
                digest,
                [digest],
                [digest, "plain text"],
                {"digest": digest},
                {digest: "digest"},
                40,
                None,
                digest,
                "String",
                "abc",
                "abc",
            ]
        ]
        for refresh, is_cached in (("force_blocking", False), ("force_cache", True)):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": query.model_dump(), "refresh": refresh},
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["results"], expected)
            self.assertEqual(response.json()["is_cached"], is_cached)

    def test_concurrency_limit_returns_friendly_message_without_internal_key(self):
        # A concurrency block must surface as a 429 with a user-facing message — not str(exc),
        # which embeds the limiter's internal Redis key + task id and used to leak into the UI.
        raw = "Exceeded maximum concurrency limit: 30 for key: app:query:per-org:abc and task: def"
        with patch("posthog.api.query.process_query_model", side_effect=ConcurrencyLimitExceeded(raw)):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": HogQLQuery(query="select 1").model_dump()},
            )
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response["Retry-After"], str(CONCURRENCY_LIMIT_RETRY_AFTER_SECONDS))
        detail = response.json()["detail"]
        self.assertTrue(detail.startswith(CONCURRENCY_LIMIT_USER_MESSAGE), detail)
        self.assertIn(f"Expected available in {CONCURRENCY_LIMIT_RETRY_AFTER_SECONDS} seconds.", detail)
        self.assertNotIn("app:query:per-org", detail)

    @parameterized.expand(
        [
            ("served_from_cache", True, False),
            ("fresh_failure", False, True),
        ]
    )
    def test_served_from_query_failure_cache_is_not_recaptured(self, _name, served_from_cache, expect_capture):
        error = ClickHouseQueryTimeOut("failed the same way 3 times in a row")
        if served_from_cache:
            error.served_from_query_failure_cache = True  # type: ignore[attr-defined]
        with (
            patch("posthog.api.query.process_query_model", side_effect=error),
            patch("posthog.api.query.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": HogQLQuery(query="select 1").model_dump()},
            )
        self.assertEqual(response.status_code, ClickHouseQueryTimeOut.status_code)
        self.assertNotIn("Retry-After", response)
        self.assertEqual(mock_capture.called, expect_capture)

    @parameterized.expand(
        [
            (
                "known_code",
                158,
                "This query reads or returns more data than the limit allows. Use a shorter date range, "
                "add filters, or add a LIMIT clause. Then run the query again.",
            ),
            (
                "unknown_identifier",
                47,
                "A column in this query doesn't exist in the data. Check the column names. "
                "If the query uses a view, check that the view still matches its source table.",
            ),
            (
                "unsupported_method",
                1,
                "This operation isn't supported here. Simplify the expression or use a different SQL function.",
            ),
            (
                "syntax_error",
                62,
                "ClickHouse couldn't parse the SQL generated for this query. Contact support and include the error code SYNTAX_ERROR.",
            ),
            (
                "unknown_code",
                999_999,
                "ClickHouse couldn't complete this query. Contact support and include the error code 999999.",
            ),
            *[
                (
                    storage_error,
                    499,
                    "PostHog couldn't read from storage while running this query. Wait a few minutes, "
                    "then run the query again. If the problem continues, contact support.",
                    f"DB::Exception: {storage_error} reading managed/table.parquet (S3_ERROR)",
                )
                for storage_error in ["SlowDown", "InternalError"]
            ],
        ]
    )
    def test_internal_clickhouse_error_hides_raw_message(
        self, _name, code, expected_detail, raw_message="DB::Exception: raw server detail"
    ):
        error = InternalCHQueryError(raw_message, code=code)

        with (
            patch("posthog.api.query.process_query_model", side_effect=error),
            patch("posthog.api.query.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": HogQLQuery(query="select 1").model_dump()},
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"], expected_detail)
        mock_capture.assert_called_once_with(error)

    @parameterized.expand([("query", ClickHouseQueryTimeOut()), ("funnel udf", ClickHouseUDFTimeOut())])
    def test_a_timeout_carries_the_query_timeout_code(self, _name, error):
        with patch("posthog.api.query.process_query_model", side_effect=error):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": HogQLQuery(query="select 1").model_dump()},
            )

        self.assertEqual(response.json()["code"], "query_timeout")

    @parameterized.expand(
        [
            ("timeout", ClickHouseQueryTimeOut("query timed out"), ClickHouseQueryTimeOut.status_code),
            ("internal clickhouse error", InternalCHQueryError("too many rows", code=158), 500),
        ]
    )
    def test_a_killed_run_puts_its_scan_on_the_error_body(self, _name, error, expected_status):
        error.cache_key = "cache_key_1"
        error.query_scan = {"rows_read": 41_200, "duration_ms": 19_000, "killed": True, "analysis_requested": True}

        with patch("posthog.api.query.process_query_model", side_effect=error):
            response = self.client.post(
                f"/api/environments/{self.team.id}/query/",
                {"query": HogQLQuery(query="select 1").model_dump()},
            )

        self.assertEqual(response.status_code, expected_status)
        # Without the cache key on the failure the caller cannot read the stored analysis.
        extra = response.json()["extra"]
        self.assertEqual(extra["cache_key"], "cache_key_1")
        self.assertEqual(extra["query_scan"]["killed"], True)

    @snapshot_clickhouse_queries
    def test_select_hogql_expressions(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val3"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = EventsQuery(
                select=[
                    "properties.key",
                    "event",
                    "distinct_id",
                    "concat(event, ' ', properties.key)",
                ]
            )
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(
                response,
                response
                | {
                    "columns": [
                        "properties.key",
                        "event",
                        "distinct_id",
                        "concat(event, ' ', properties.key)",
                    ],
                    "hasMore": False,
                    "results": [
                        ["test_val1", "sign up", "2", "sign up test_val1"],
                        ["test_val2", "sign out", "2", "sign out test_val2"],
                        ["test_val2", "sign out", "2", "sign out test_val2"],
                        ["test_val3", "sign out", "2", "sign out test_val3"],
                    ],
                    "types": ["Nullable(String)", "String", "String", "String"],
                },
            )

            query.select = ["*", "event"]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(response["columns"], ["*", "event"])
            self.assertIn("Tuple(", response["types"][0])
            self.assertEqual(response["types"][1], "String")
            self.assertEqual(len(response["results"]), 4)
            self.assertIsInstance(response["results"][0][0], dict)
            self.assertIsInstance(response["results"][0][1], str)

            query.select = ["properties", "event"]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(
                sorted(row[1] for row in response["results"]), ["sign out", "sign out", "sign out", "sign up"]
            )

            query.select = ["count()", "event"]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(
                response,
                response
                | {
                    "columns": ["count()", "event"],
                    "hasMore": False,
                    "types": ["UInt64", "String"],
                    "results": [[3, "sign out"], [1, "sign up"]],
                },
            )

            query.select = ["count()", "event"]
            query.where = ["event == 'sign up' or like(properties.key, '%val2')"]
            query.orderBy = ["count() DESC", "event"]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(
                response,
                response
                | {
                    "columns": ["count()", "event"],
                    "hasMore": False,
                    "types": ["UInt64", "String"],
                    "results": [[2, "sign out"], [1, "sign up"]],
                },
            )

    @patch("posthog.api.services.query.get_query_runner_or_none")
    def test_hogql_autocomplete_bypasses_query_runner(self, mock_get_query_runner_or_none):
        query = HogQLAutocomplete(
            kind="HogQLAutocomplete",
            query="select event from events",
            language=HogLanguage.HOG_QL,
            startPosition=6,
            endPosition=6,
        )

        result = process_query_model(self.team, query, user=self.user)

        self.assertIn("suggestions", result.model_dump())  # type: ignore
        mock_get_query_runner_or_none.assert_not_called()

    @also_test_with_materialized_columns(["key"])
    @snapshot_clickhouse_queries
    def test_hogql_property_filter(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = EventsQuery(
                select=[
                    "event",
                    "distinct_id",
                    "properties.key",
                    "'a%sd'",
                    "concat(event, ' ', properties.key)",
                ]
            )

            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 4)

            query.properties = [HogQLPropertyFilter(type="hogql", key="'a%sd' == 'foo'")]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 0)

            query.properties = [HogQLPropertyFilter(type="hogql", key="'a%sd' == 'a%sd'")]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 4)

            query.properties = [HogQLPropertyFilter(type="hogql", key="properties.key == 'test_val2'")]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 2)

    @also_test_with_materialized_columns(event_properties=["key", "path"])
    @snapshot_clickhouse_queries
    def test_event_property_filter(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = EventsQuery(
                select=[
                    "event",
                    "distinct_id",
                    "properties.key",
                    "'a%sd'",
                    "concat(event, ' ', properties.key)",
                ]
            )
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 4)

            query.properties = [
                EventPropertyFilter(
                    type="event",
                    key="key",
                    value="test_val3",
                    operator=PropertyOperator.EXACT,
                )
            ]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 1)

            query.properties = [
                EventPropertyFilter(
                    type="event",
                    key="path",
                    value="/",
                    operator=PropertyOperator.ICONTAINS,
                )
            ]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 1)

    @also_test_with_materialized_columns(event_properties=["key"], person_properties=["email"])
    @snapshot_clickhouse_queries
    def test_person_property_filter(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = EventsQuery(
                select=[
                    "event",
                    "distinct_id",
                    "properties.key",
                    "'a%sd'",
                    "concat(event, ' ', properties.key)",
                ],
                properties=[
                    PersonPropertyFilter(
                        type="person",
                        key="email",
                        value="tom@posthog.com",
                        operator=PropertyOperator.EXACT,
                    )
                ],
            )
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 2)

    @parameterized.expand(
        [
            (
                {"kind": "EventsQuery", "select": ["timestamp + 'string'"]},
                "`plus` cannot combine DateTime64 and String",
            ),
            ({"kind": "HogQLQuery", "query": "SELECT [1] > 7"}, "The > operator cannot compare Array"),
        ]
    )
    def test_argument_type_error_names_the_operation(self, query: dict[str, object], detail: str) -> None:
        with time_machine.travel("2024-10-16 22:10:29.691212", tick=False):
            response_post = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query})
            self.assertEqual(response_post.status_code, status.HTTP_400_BAD_REQUEST)

            response = response_post.json()
            self.assertEqual(response["type"], "validation_error")
            self.assertEqual(response["code"], "illegal_type_of_argument")
            self.assertEqual(response["attr"], None)
            self.assertIn(detail, response["detail"])

    def test_hogql_error_is_enriched_with_metadata(self):
        query = {"kind": "HogQLQuery", "query": "SELECT user_id FROM events LIMIT 1"}

        response_post = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query})
        self.assertEqual(response_post.status_code, status.HTTP_400_BAD_REQUEST)

        response = response_post.json()
        self.assertEqual(response["type"], "validation_error")

        self.assertIn("Tables referenced: events", response["detail"])

        self.assertIn("extra", response)
        self.assertIn("hogql_metadata", response["extra"])
        metadata = response["extra"]["hogql_metadata"]
        self.assertFalse(metadata["isValid"])
        self.assertEqual(metadata["table_names"], ["events"])
        self.assertTrue(len(metadata["errors"]) > 0)
        first_error = metadata["errors"][0]
        self.assertIn("user_id", first_error["message"])
        self.assertIsNotNone(first_error.get("start"))
        self.assertIsNotNone(first_error.get("end"))
        self.assertIn("Did you mean", first_error["message"])

    @patch(
        "posthog.clickhouse.client.execute._annotate_tagged_query", return_value=("SELECT 1&&&", QueryTags())
    )  # Erroneously constructed SQL
    def test_unsafe_clickhouse_error_is_swallowed(self, sqlparse_format_mock):
        query = {"kind": "EventsQuery", "select": ["timestamp"]}

        response_post = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query})
        self.assertEqual(response_post.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

    @also_test_with_materialized_columns(event_properties=["key", "path"])
    @snapshot_clickhouse_queries
    def test_property_filter_aggregations(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = EventsQuery(select=["properties.key", "count()"])
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 3)

            query.where = ["count() > 1"]
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 1)

    @snapshot_clickhouse_queries
    def test_select_event_person(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            person = _create_person(
                properties={"name": "Tom", "email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = EventsQuery(
                select=["event", "person", "person -- P"],
                orderBy=["timestamp DESC"] if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else None,
            )
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 4)
            self.assertEqual(response["results"][0][1], {"distinct_id": "4"})
            self.assertEqual(response["results"][1][1], {"distinct_id": "3"})
            self.assertEqual(response["results"][1][2], {"distinct_id": "3"})
            expected_user = {
                "uuid": str(person.uuid),
                "properties": {"name": "Tom", "email": "tom@posthog.com"},
                "distinct_id": "2",
                "created_at": "2020-01-10T12:00:00Z",
            }
            self.assertEqual(response["results"][2][1], expected_user)
            self.assertEqual(response["results"][3][1], expected_user)
            self.assertEqual(response["results"][3][2], expected_user)

    @snapshot_clickhouse_queries
    def test_events_query_all_time_date(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"name": "Tom", "email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2021-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2022-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2023-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2023-01-12 12:14:00", tick=False):
            query = EventsQuery(select=["event"], after="all")
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 4)

            query = EventsQuery(select=["event"], before="-1y", after="all")
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 3)

            query = EventsQuery(select=["event"], before="2022-01-01", after="-4y")
            response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            self.assertEqual(len(response["results"]), 2)

    @also_test_with_materialized_columns(event_properties=["key"])
    @snapshot_clickhouse_queries
    def test_full_hogql_query(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = HogQLQuery(query="select event, distinct_id, properties.key from events order by timestamp")
            api_response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()}).json()
            response = CachedHogQLQueryResponse.model_validate(api_response)

            self.assertEqual(response.results and len(response.results), 4)
            self.assertEqual(
                response.results,
                [
                    ["sign up", "2", "test_val1"],
                    ["sign out", "2", "test_val2"],
                    ["sign out", "3", "test_val2"],
                    ["sign out", "4", "test_val3"],
                ],
            )

    def test_query_with_source(self):
        query = {
            "kind": "DataTableNode",
            "source": {
                "kind": "HogQLQuery",
                "query": "SELECT event from events",
            },
        }
        response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("posthog.hogql_queries.query_runner.QueryRunner.run", side_effect=RuntimeError("source query failed"))
    def test_data_visualization_source_error_is_not_chained_to_wrapper_runner_lookup(self, _mock_run):
        query = {
            "kind": "DataVisualizationNode",
            "source": {
                "kind": "HogQLQuery",
                "query": "SELECT 1",
            },
        }

        with self.assertRaises(RuntimeError) as raised:
            process_query_dict(team=self.team, query_json=query)

        self.assertIsNone(raised.exception.__context__)

    def test_query_not_supported(self):
        query = {
            "kind": "SavedInsightNode",
            "shortId": "123",
        }
        response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "Unsupported query kind: SavedInsightNode", response.content)

    @patch("posthog.hogql.constants.DEFAULT_RETURNED_ROWS", 10)
    @patch("posthog.hogql.constants.MAX_SELECT_RETURNED_ROWS", 15)
    def test_full_hogql_query_limit(self, MAX_SELECT_RETURNED_ROWS=15, DEFAULT_RETURNED_ROWS=10):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            for _ in range(20):
                _create_event(
                    team=self.team,
                    event="sign up",
                    distinct_id=random_uuid,
                    properties={"key": "test_val1"},
                )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            response = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "HogQLQuery",
                    "query": f"select event from events where distinct_id='{random_uuid}'",
                },
            )
        assert isinstance(response, CachedHogQLQueryResponse)
        self.assertEqual(len(response.results), 10)

    @patch("posthog.hogql.constants.DEFAULT_RETURNED_ROWS", 10)
    @patch("posthog.hogql.constants.CSV_EXPORT_LIMIT", 15)
    def test_full_hogql_query_limit_exported(self, CSV_EXPORT_LIMIT=15, DEFAULT_RETURNED_ROWS=10):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            for _ in range(20):
                _create_event(
                    team=self.team,
                    event="sign up",
                    distinct_id=random_uuid,
                    properties={"key": "test_val1"},
                )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            response = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "HogQLQuery",
                    "query": f"select event from events where distinct_id='{random_uuid}'",
                },
                limit_context=LimitContext.EXPORT,  # This is the only difference
            )
        assert isinstance(response, CachedHogQLQueryResponse)
        self.assertEqual(len(response.results), 15)

    @patch("posthog.api.query.process_query_model")
    def test_query_limit_context_posthog_ai(self, mock_process_query_model):
        mock_process_query_model.return_value = {"results": []}
        self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {"kind": "HogQLQuery", "query": "select 1"},
                "limit_context": "posthog_ai",
            },
        )
        mock_process_query_model.assert_called_once()
        self.assertEqual(mock_process_query_model.call_args[1]["limit_context"], LimitContext.POSTHOG_AI)
        # The posthog_ai limit context also retags the analytics source, so Max's insight tiles
        # (browser session requests that would otherwise read as "web") are attributed to posthog_ai.
        self.assertEqual(mock_process_query_model.call_args[1]["analytics_props"]["source"], EventSource.POSTHOG_AI)

    @patch("posthog.api.query.process_query_model")
    def test_query_limit_context_default(self, mock_process_query_model):
        mock_process_query_model.return_value = {"results": []}
        self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {"kind": "HogQLQuery", "query": "select 1"},
            },
        )
        mock_process_query_model.assert_called_once()
        # HogQLQuery is an insight query, so it gets QUERY_ASYNC by default
        self.assertEqual(mock_process_query_model.call_args[1]["limit_context"], LimitContext.QUERY_ASYNC)

    def test_query_limit_context_invalid_value(self):
        api_response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {"kind": "HogQLQuery", "query": "select 1"},
                "limit_context": "export",
            },
        )
        self.assertEqual(api_response.status_code, 400)

    @patch("posthog.hogql.constants.DEFAULT_RETURNED_ROWS", 10)
    @patch("posthog.hogql.constants.MAX_SELECT_RETURNED_ROWS", 15)
    def test_full_events_query_limit(self, MAX_SELECT_RETURNED_ROWS=15, DEFAULT_RETURNED_ROWS=10):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            for _ in range(20):
                _create_event(
                    team=self.team,
                    event="sign up",
                    distinct_id=random_uuid,
                    properties={"key": "test_val1"},
                )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            response = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "EventsQuery",
                    "select": ["event"],
                    "where": [f"distinct_id = '{random_uuid}'"],
                },
            )

        assert isinstance(response, CachedEventsQueryResponse)
        self.assertEqual(len(response.results), 10)

    @patch("posthog.hogql.constants.DEFAULT_RETURNED_ROWS", 10)
    @patch("posthog.hogql.constants.CSV_EXPORT_LIMIT", 15)
    def test_full_events_query_limit_exported(self, CSV_EXPORT_LIMIT=15, DEFAULT_RETURNED_ROWS=10):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            for _ in range(20):
                _create_event(
                    team=self.team,
                    event="sign up",
                    distinct_id=random_uuid,
                    properties={"key": "test_val1"},
                )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            response = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "EventsQuery",
                    "select": ["event"],
                    "where": [f"distinct_id = '{random_uuid}'"],
                },
                limit_context=LimitContext.EXPORT,
            )

        assert isinstance(response, CachedEventsQueryResponse)
        self.assertEqual(len(response.results), 15)

    def test_property_definition_annotation_does_not_break_things(self):
        PropertyDefinition.objects.create(team=self.team, name="$browser", property_type=PropertyType.String)

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            response = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "EventsQuery",
                    "select": ["event"],
                    # This used to cause query failure when tried to add an annotation for a node without location
                    # (which properties.$browser is in this case)
                    "properties": [
                        {
                            "type": "event",
                            "key": "$browser",
                            "operator": "is_not",
                            "value": "Foo",
                        }
                    ],
                },
            )
        assert isinstance(response, CachedEventsQueryResponse)
        self.assertEqual(response.columns, ["event"])

    def test_invalid_query_kind(self):
        api_response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": {"kind": "Tomato Soup"}})
        self.assertEqual(api_response.status_code, 400)
        self.assertEqual(api_response.json()["code"], "parse_error")
        self.assertIn("1 validation error for QueryRequest", api_response.json()["detail"], api_response.content)
        self.assertIn(
            "Input tag 'Tomato Soup' found using 'kind' does not match any of the expected tags",
            api_response.json()["detail"],
            api_response.content,
        )

    def test_missing_query(self):
        api_response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": {}})
        self.assertEqual(api_response.status_code, 400)

    def test_missing_body(self):
        api_response = self.client.post(f"/api/environments/{self.team.id}/query/")
        self.assertEqual(api_response.status_code, 400)

    @snapshot_clickhouse_queries
    def test_full_hogql_query_view(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:12:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="3",
                properties={"key": "test_val2"},
            )
        with time_machine.travel("2020-01-10 12:13:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="4",
                properties={"key": "test_val3", "path": "a/b/c"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            self.client.post(
                f"/api/environments/{self.team.id}/warehouse_saved_queries/",
                {
                    "name": "event_view",
                    "query": {
                        "kind": "HogQLQuery",
                        "query": f"select event AS event, distinct_id as distinct_id, properties.key as key from events order by timestamp",
                    },
                },
            )
            query = HogQLQuery(query="select event, distinct_id, key from event_view")
            api_response = self.client.post(f"/api/environments/{self.team.id}/query/", {"query": query.dict()})
            response = CachedHogQLQueryResponse.model_validate(api_response.json())

            self.assertEqual(api_response.status_code, 200)
            self.assertEqual(len(response.results), 4)
            self.assertEqual(
                response.results,
                [
                    ["sign up", "2", "test_val1"],
                    ["sign out", "2", "test_val2"],
                    ["sign out", "3", "test_val2"],
                    ["sign out", "4", "test_val3"],
                ],
            )

    @parameterized.expand([("session", False), ("personal_api_key", True)])
    def test_native_events_table_rejects_a_whole_properties_calculation_from_an_api_key_only(self, _name, api_key):
        headers = (
            {"Authorization": f"Bearer {self.create_personal_api_key_with_scopes(['query:read'])}"} if api_key else {}
        )
        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT toString(properties) FROM events LIMIT 1"}},
            format="json",
            headers=headers,
        )

        if api_key and settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert response.status_code == 400, response.content
            assert "whole properties column" in response.json()["detail"]
        else:
            assert response.status_code == 200, response.content

    @snapshot_clickhouse_queries
    def test_full_hogql_query_async(self):
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            _create_person(
                properties={"email": "tom@posthog.com"},
                distinct_ids=["2", "some-random-uid"],
                team=self.team,
                immediate=True,
            )
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id="2",
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 12:11:00", tick=False):
            _create_event(
                team=self.team,
                event="sign out",
                distinct_id="2",
                properties={"key": "test_val2"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            query = HogQLQuery(query="select * from events")
            api_response = self.client.post(
                f"/api/environments/{self.team.id}/query/", {"query": query.dict(), "refresh": "force_async"}
            )

            self.assertEqual(api_response.status_code, 202)  # This means "Accepted" (for processing)
            self.assertEqual(
                api_response.json(),
                {
                    "query_status": {
                        "complete": False,
                        "pickup_time": None,
                        "end_time": None,
                        "error": False,
                        "error_message": None,
                        "error_code": None,
                        "bytes_read": None,
                        "budget_remaining_bytes": None,
                        "expiration_time": mock.ANY,
                        "id": mock.ANY,
                        "query_async": True,
                        "results": None,
                        "start_time": "2020-01-10T12:14:00Z",
                        "task_id": mock.ANY,
                        "team_id": mock.ANY,
                        "insight_id": mock.ANY,
                        "dashboard_id": mock.ANY,
                        "query_progress": None,
                        "labels": [
                            f"{PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX}{resource}"
                            for resource in ("logs", "metrics", "tracing")
                        ],
                        "cache_key": None,
                        "query_scan": None,
                    }
                },
            )

    def test_full_hogql_query_values(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-10 12:00:00", tick=False):
            for _ in range(20):
                _create_event(
                    team=self.team,
                    event="sign up",
                    distinct_id=random_uuid,
                    properties={"key": "test_val1"},
                )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 12:14:00", tick=False):
            response = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "HogQLQuery",
                    "query": "select count() from events where distinct_id = {random_uuid}",
                    "values": {"random_uuid": random_uuid},
                },
            )

        assert isinstance(response, CachedHogQLQueryResponse)
        self.assertEqual(response.results[0][0], 20)

    def test_dashboard_filters_applied(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-07 12:00:00", tick=False):
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id=random_uuid,
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 15:00:00", tick=False):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=random_uuid,
                properties={"key": "test_val1"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 19:00:00", tick=False):
            response_without_dashboard_filters = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "HogQLQuery",
                    "query": "select count() from events where {filters}",
                },
            )
            response_with_dashboard_filters = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "HogQLQuery",
                    "query": "select count() from events where {filters}",
                },
                dashboard_filters_json={"date_from": "2020-01-09", "date_to": "2020-01-11"},
            )

        assert isinstance(response_without_dashboard_filters, CachedHogQLQueryResponse)
        self.assertEqual(response_without_dashboard_filters.results, [(2,)])
        assert isinstance(response_with_dashboard_filters, CachedHogQLQueryResponse)
        self.assertEqual(response_with_dashboard_filters.results, [(1,)])

    def test_dashboard_filters_applied_with_source(self):
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        with time_machine.travel("2020-01-07 12:00:00", tick=False):
            _create_event(
                team=self.team,
                event="sign up",
                distinct_id=random_uuid,
                properties={"key": "test_val1"},
            )
        with time_machine.travel("2020-01-10 15:00:00", tick=False):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=random_uuid,
                properties={"key": "test_val1"},
            )
        flush_persons_and_events()

        with time_machine.travel("2020-01-10 19:00:00", tick=False):
            response_without_dashboard_filters = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "DataVisualizationNode",
                    "source": {
                        "kind": "HogQLQuery",
                        "query": "select count() from events where {filters}",
                    },
                },
            )
            response_with_dashboard_filters = process_query_dict(
                team=self.team,
                query_json={
                    "kind": "DataVisualizationNode",
                    "source": {
                        "kind": "HogQLQuery",
                        "query": "select count() from events where {filters}",
                    },
                },
                dashboard_filters_json={"date_from": "2020-01-09", "date_to": "2020-01-11"},
            )

        assert isinstance(response_without_dashboard_filters, CachedHogQLQueryResponse)
        self.assertEqual(response_without_dashboard_filters.results, [(2,)])
        assert isinstance(response_with_dashboard_filters, CachedHogQLQueryResponse)
        self.assertEqual(response_with_dashboard_filters.results, [(1,)])

    def test_dashboard_variables_overrides(self):
        variable = InsightVariable.objects.create(
            team=self.team, name="Test", code_name="test", default_value="some_default_value", type="String"
        )
        variable_id = str(variable.pk)
        variable_override_value = "helloooooo"

        api_response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select {variables.test}",
                    "explain": True,
                    "filters": {"dateRange": {"date_from": "-7d"}},
                    "variables": {
                        variable_id: {
                            "variableId": variable_id,
                            "code_name": variable.code_name,
                            "value": variable_override_value,
                        }
                    },
                },
                "client_query_id": "5d92fb51-5088-45e8-91b2-843aef3d69bd",
                "filters_override": None,
                "variables_override": {
                    variable_id: {
                        "code_name": variable.code_name,
                        "variableId": variable_id,
                        "value": variable_override_value,
                    }
                },
            },
        ).json()

        response = CachedHogQLQueryResponse.model_validate(api_response)
        assert response.results[0][0] == variable_override_value


class TestManagedTrinoRawQuery(APIBaseTest):
    def _organization_credential_source(self, *, legacy: bool) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            source_id="managed-source",
            connection_id="managed-connection",
            destination_id="managed-destination",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix=MANAGED_WAREHOUSE_SOURCE_PREFIX,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            connection_metadata=(
                {"engine": "duckdb", "system_managed": True, "credential_kind": "org_root"}
                if legacy
                else {
                    "engine": "duckdb",
                    "system_managed": True,
                    "credential_kind": "duckgres_service",
                    "lifecycle_generation": 1,
                }
            ),
            job_inputs=(
                {
                    "host": "warehouse.example.com",
                    "port": 5432,
                    "database": "ducklake",
                    "user": "org-root",
                    "password": "fake-root-password",
                }
                if legacy
                else {}
            ),
        )

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, False, "execution_target", 200),
            ("admin", OrganizationMembership.Level.ADMIN, False, "execution_target", 200),
            ("owner", OrganizationMembership.Level.OWNER, False, "execution_target", 200),
            ("restricted_api_key", OrganizationMembership.Level.ADMIN, True, "execution_target", 400),
            ("member_trino_connection", OrganizationMembership.Level.MEMBER, False, "trino_connection", 200),
            ("restricted_api_key_trino_connection", OrganizationMembership.Level.ADMIN, True, "trino_connection", 400),
            (
                "restricted_api_key_duckgres_connection",
                OrganizationMembership.Level.ADMIN,
                True,
                "duckgres_connection",
                400,
            ),
            (
                "restricted_api_key_legacy_organization_login",
                OrganizationMembership.Level.ADMIN,
                True,
                "legacy_connection",
                400,
            ),
        ]
    )
    def test_raw_managed_warehouse_execution_requires_a_project_browser_session(
        self, _name: str, membership_level: int, token: bool, route: str, expected_status: int
    ) -> None:
        self.organization_membership.level = membership_level
        self.organization_membership.save()
        headers = {}
        if token:
            value = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="project-restricted query",
                user=self.user,
                secure_value=hash_key_value(value),
                scopes=["query:read"],
                scoped_teams=[self.team.pk],
            )
            headers["Authorization"] = f"Bearer {value}"
        query: dict[str, object] = {"kind": "HogQLQuery", "query": "SELECT 1", "sendRawQuery": True}
        if route == "execution_target":
            query["executionTarget"] = "managed_trino"
        else:
            query["connectionId"] = str(self._organization_credential_source(legacy=route == "legacy_connection").id)
        result = HogQLQueryResponse(results=[[1]], columns=["value"], types=[["value", "Int64"]])
        with (
            patch("posthoganalytics.feature_enabled", return_value=route != "duckgres_connection"),
            patch(
                "posthog.hogql_queries.hogql_query_runner.execute_managed_trino_query", return_value=result
            ) as execute_on_target,
            patch(
                "posthog.hogql_queries.hogql_query_runner.execute_hogql_query", return_value=result
            ) as execute_on_connection,
        ):
            response = self.client.post(
                f"/api/projects/{self.team.pk}/query/",
                {"query": query},
                format="json",
                headers=headers,
            )
        execute = execute_on_target if route == "execution_target" else execute_on_connection
        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 200:
            self.assertEqual(response.json()["results"], [[1]])
            execute.assert_called_once()
        else:
            self.assertIn("browser session", response.json()["detail"])
            execute.assert_not_called()


class TestQueryRetrieve(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team_id = self.team.pk
        self.valid_query_id = "12345"
        self.invalid_query_id = "invalid-query-id"
        self.redis_client_mock = mock.Mock()
        self.redis_get_patch = mock.patch("posthog.redis.get_client", return_value=self.redis_client_mock)
        self.redis_get_patch.start()

    def tearDown(self):
        self.redis_get_patch.stop()

    def test_with_valid_query_id(self):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "error": False,
                "complete": True,
                "results": ["result1", "result2"],
            }
        ).encode()
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["query_status"]["complete"], True, response.content)

    def test_with_invalid_query_id(self):
        self.redis_client_mock.get.return_value = None
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.invalid_query_id}/")
        self.assertEqual(response.status_code, 404)

    def test_completed_query(self):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "complete": True,
                "results": ["result1", "result2"],
            }
        ).encode()
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["query_status"]["complete"])

    def test_running_query(self):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "complete": False,
            }
        ).encode()
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 202)
        self.assertFalse(response.json()["query_status"]["complete"])

    @parameterized.expand(
        [
            ("ready", True, 200),
            ("revoked", False, 404),
        ]
    )
    def test_managed_warehouse_query_status_checks_reader_readiness_without_feature_flag_lookup(
        self, _name: str, reader_configured: bool, expected_status: int
    ) -> None:
        source = ExternalDataSource.objects.create(
            source_id="managed-source",
            connection_id="managed-connection",
            destination_id="managed-destination",
            team=self.team,
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.POSTGRES,
            prefix=MANAGED_WAREHOUSE_SOURCE_PREFIX,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            direct_query_enabled=True,
            connection_metadata={
                "engine": "duckdb",
                "system_managed": True,
                "credential_kind": "project_reader",
                "reader_configured": reader_configured,
            },
            job_inputs={
                "host": "managed.example.com",
                "port": 5432,
                "database": "ducklake",
                "user": f"posthog_team_{self.team.id}",
                "password": "reader-password",
            },
        )
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "complete": True,
                "labels": [f"{MANAGED_WAREHOUSE_QUERY_STATUS_LABEL_PREFIX}{source.id}"],
                "results": ["result1"],
            }
        ).encode()

        with patch(
            "posthog.permissions.posthog_feature_flag_enabled",
            side_effect=AssertionError("query-status authorization must not evaluate a product feature flag"),
        ) as feature_flag_lookup:
            response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")

        self.assertEqual(response.status_code, expected_status)
        feature_flag_lookup.assert_not_called()
        if not reader_configured:
            self.assertEqual(response.json()["detail"], MANAGED_WAREHOUSE_QUERY_UNAVAILABLE_MESSAGE)
            self.assertEqual(response.json()["code"], MANAGED_WAREHOUSE_QUERY_UNAVAILABLE_CODE)
            self.assertNotIn(self.valid_query_id, response.json()["detail"])
            self.assertNotIn(str(self.team_id), response.json()["detail"])

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, False, 200),
            ("admin", OrganizationMembership.Level.ADMIN, False, 200),
            ("restricted_api_key", OrganizationMembership.Level.ADMIN, True, 403),
        ]
    )
    def test_raw_trino_results_require_current_project_access_and_browser_session(
        self, _name: str, membership_level: int, token: bool, expected_status: int
    ) -> None:
        self.organization_membership.level = membership_level
        self.organization_membership.save()
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "complete": True,
                "labels": [MANAGED_TRINO_RAW_QUERY_STATUS_LABEL],
                "results": ["warehouse result"],
            }
        ).encode()
        headers = {}
        if token:
            value = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="project-restricted query results",
                user=self.user,
                secure_value=hash_key_value(value),
                scopes=["query:read"],
                scoped_teams=[self.team.pk],
            )
            headers["Authorization"] = f"Bearer {value}"
        response = self.client.get(f"/api/projects/{self.team.pk}/query/{self.valid_query_id}/", headers=headers)
        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 200:
            self.assertEqual(response.json()["query_status"]["results"], ["warehouse result"])
            self.organization_membership.delete()
            response = self.client.get(f"/api/projects/{self.team.pk}/query/{self.valid_query_id}/")
            self.assertEqual(response.status_code, 403, response.content)
            self.assertNotIn("warehouse result", response.content.decode())
        else:
            self.assertNotIn("warehouse result", response.content.decode())

    def test_warehouse_native_results_require_connection_access(self) -> None:
        # Every member of the team can fetch an async status by id. The totals came from the customer's warehouse,
        # so a viewer who may not read the connection in full must not get them.
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="bigquery",
            source_type=ExternalDataSourceType.BIGQUERY,
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={},
        )
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "complete": True,
                "labels": [f"{WAREHOUSE_NATIVE_QUERY_STATUS_LABEL_PREFIX}{source.id}"],
                "results": ["warehouse totals"],
            }
        ).encode()

        with patch(
            "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled", return_value=True
        ):
            response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["query_status"]["results"], ["warehouse totals"])

            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            AccessControl.objects.create(team=self.team, resource="external_data_source", access_level="none")
            response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")

        self.assertEqual(response.status_code, 403, response.content)
        self.assertNotIn("warehouse totals", response.content.decode())

        # A sharing token reaches this endpoint without a user, so no connection access can be checked for it.
        share = SharingConfiguration.objects.create(team=self.team, enabled=True)
        self.client.logout()
        with patch(
            "products.experiments.backend.warehouse_native_sources.bigquery_direct_query_enabled", return_value=True
        ):
            response = self.client.get(
                f"/api/environments/{self.team.id}/query/{self.valid_query_id}/?sharing_access_token={share.access_token}"
            )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertNotIn("warehouse totals", response.content.decode())

    def test_failed_query_with_internal_error(self):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "error": True,
                "error_message": None,
            }
        ).encode()
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 500)
        self.assertTrue(response.json()["query_status"]["error"])

    @parameterized.expand(
        [
            (
                "server_failure",
                "too_many_parts",
                "The database had a temporary problem while it ran this query. Wait a few minutes, "
                "then run the query again. If the problem continues, contact support.",
            ),
            (
                "future_error",
                "clickhouse_999999",
                "ClickHouse couldn't complete this query. Contact support and include the error code 999999.",
            ),
            (
                "internal_query_rejection",
                "unknown_identifier",
                "A column in this query doesn't exist in the data. Check the column names. "
                "If the query uses a view, check that the view still matches its source table.",
            ),
        ]
    )
    def test_explained_internal_failure_keeps_http_500(self, _name, error_code, message):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "error": True,
                "error_message": None,
                "error_code": error_code,
            }
        ).encode()
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["query_status"]["error_message"], message)
        self.assertEqual(response.json()["query_status"]["error_code"], error_code)

    @parameterized.expand(
        [
            ("validation", "Try changing the time range", None),
            ("timeout", "Query timed out", "error"),
            ("memory_limit", "Query memory limit exceeded", "clickhouse_memory_limit_exceeded"),
        ]
    )
    def test_failed_query_with_exposed_error(self, _name, message, error_code):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "error": True,
                "error_message": message,
                "error_code": error_code,
            }
        ).encode()
        response = self.client.get(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["query_status"]["error"])
        self.assertEqual(response.json()["query_status"]["error_message"], message)

    def test_destroy(self):
        self.redis_client_mock.get.return_value = json.dumps(
            {
                "id": self.valid_query_id,
                "team_id": self.team_id,
                "error": True,
                "error_message": "Query failed",
            }
        ).encode()
        response = self.client.delete(f"/api/environments/{self.team.id}/query/{self.valid_query_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.redis_client_mock.delete.call_count, 2)


SHOW_FLAG = QueryScanFlag(mode=QueryScanMode.SHOW, floor_ms=1000, event_ratio=0.1, persons_ratio=0.5)
LOG_ONLY_FLAG = QueryScanFlag(mode=QueryScanMode.LOG_ONLY, floor_ms=1000, event_ratio=0.1, persons_ratio=0.5)

A_STORED_SCAN = stored_slot(
    QueryScanAnalysis(
        range_share=0.8,
        project_share=0.25,
        findings=[
            build_warning(
                kind=QueryScanFindingKind.NO_EVENT_FILTER,
                cause=FindingCause.EVENT_FILTER_INSIDE_OR,
                query_kind="HogQLQuery",
            )
        ],
    )
)
A_CLAIMED_SCAN = json.dumps({"pending": True})


class TestQueryScan(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.redis_client_mock = mock.Mock()
        patcher = mock.patch("posthog.query_scan.slot.query_cache_raw_client", return_value=self.redis_client_mock)
        patcher.start()
        self.addCleanup(patcher.stop)
        flag_patcher = mock.patch("posthog.api.query.get_query_scan_flag", return_value=SHOW_FLAG)
        self.flag_mock = flag_patcher.start()
        self.addCleanup(flag_patcher.stop)

    def test_returns_the_stored_scan(self):
        self.redis_client_mock.get.return_value = A_STORED_SCAN

        response = self.client.get(f"/api/environments/{self.team.id}/query/scan/cache_key_1/")

        self.assertEqual(response.status_code, 200, response.content)
        analysis = response.json()["analysis"]
        self.assertEqual(analysis["range_share"], 0.8)
        self.assertEqual(analysis["project_share"], 0.25)
        self.assertEqual([finding["kind"] for finding in analysis["findings"]], ["no_event_filter"])
        # "Fix with AI" sends this, so the endpoint builds it rather than the client.
        self.assertIn("- no_event_filter (in_or):", analysis["assistant_prompt"])

    def test_answers_with_an_empty_body_while_the_job_runs(self):
        # A client polls until an analysis arrives, so "not yet" has to differ from the 404 that
        # ends the poll.
        self.redis_client_mock.get.return_value = A_CLAIMED_SCAN

        response = self.client.get(f"/api/environments/{self.team.id}/query/scan/cache_key_1/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {})

    @parameterized.expand(
        [
            ("the query was never analyzed", None, SHOW_FLAG),
            # `log_only` collects the analysis without showing it to anyone, so the endpoint that
            # serves it to a client has to stay closed on that mode.
            ("the team is in log-only mode", A_STORED_SCAN, LOG_ONLY_FLAG),
            ("the flag is off", A_STORED_SCAN, None),
        ]
    )
    def test_returns_404_when(self, _name, stored, flag):
        self.redis_client_mock.get.return_value = stored
        self.flag_mock.return_value = flag

        response = self.client.get(f"/api/environments/{self.team.id}/query/scan/cache_key_1/")

        self.assertEqual(response.status_code, 404)


class TestQueryDraftSql(APIBaseTest):
    @patch(
        "posthog.hogql.ai.hit_openai",
        return_value=OpenAICompletion(content="SELECT 1", prompt_tokens=21, completion_tokens=37),
    )
    def test_draft_sql(self, hit_openai_mock):
        response = self.client.get(
            f"/api/environments/{self.team.id}/query/draft_sql/", {"prompt": "I need the number 1"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"sql": "SELECT 1"})
        hit_openai_mock.assert_called_once()


class TestQueryLLMFormatting(ClickhouseTestMixin, APIBaseTest):
    ENDPOINT = "query"

    @patch("posthog.api.query.process_query_model")
    def test_hogql_query_includes_formatted_results(self, mock_process_query_model):
        mock_process_query_model.return_value = {
            "results": [["sign up", 10], ["sign out", 5]],
            "columns": ["event", "count"],
            "is_cached": False,
        }

        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "select event, count() from events group by event"}},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("formatted_results", data)
        self.assertIn("sign up", data["formatted_results"])
        self.assertIn("10", data["formatted_results"])

    @patch("posthog.api.query.process_query_model")
    def test_no_formatted_results_without_header(self, mock_process_query_model):
        mock_process_query_model.return_value = {
            "results": [["sign up", 10]],
            "columns": ["event", "count"],
            "is_cached": False,
        }

        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "select event, count() from events group by event"}},
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("results", data)
        self.assertNotIn("formatted_results", data)

    @patch("posthog.api.query.process_query_model")
    def test_unsupported_query_type_omits_formatted_results(self, mock_process_query_model):
        mock_process_query_model.return_value = {
            "results": [{"event": "test"}],
            "columns": ["event"],
            "is_cached": False,
        }

        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "EventsQuery", "select": ["event"]}},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("results", data)
        self.assertNotIn("formatted_results", data)

    @patch("posthog.api.query.settings")
    @patch("posthog.api.query.process_query_model")
    def test_ee_unavailable_omits_formatted_results(self, mock_process_query_model, mock_settings):
        mock_settings.EE_AVAILABLE = False
        for attr in ("TEST", "API_QUERIES_PER_TEAM", "API_QUERIES_ENABLED", "API_QUERIES_LEGACY_TEAM_LIST"):
            setattr(mock_settings, attr, getattr(__import__("posthog").settings, attr))

        mock_process_query_model.return_value = {
            "results": [["sign up", 10]],
            "columns": ["event", "count"],
            "is_cached": False,
        }

        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "select event, count() from events group by event"}},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("results", data)
        self.assertNotIn("formatted_results", data)

    @parameterized.expand(
        [
            # An MCP caller passing a full timestamp means an exact boundary, so the range is marked
            # explicit and keeps the time of day instead of snapping to end of day.
            ("mcp_explicit_midnight", True, "2026-07-09T00:00:00Z", True),
            ("mcp_explicit_time_of_day", True, "2026-07-09T14:30:00Z", True),
            # A bare calendar day carries no time of day, so it keeps the default end-of-day rounding
            # and the last day stays in range.
            ("mcp_bare_date", True, "2026-07-09", False),
            # The web UI serialises fixed calendar ranges as naive timestamps and relies on that same
            # rounding, so a non-MCP request must never have its boundary marked explicit.
            ("non_mcp_explicit_timestamp", False, "2026-07-09T00:00:00Z", False),
        ]
    )
    @patch("posthog.api.query.process_query_model")
    def test_explicit_date_boundary_marking(
        self, _name, is_mcp_client, date_to, expected_explicit, mock_process_query_model
    ):
        mock_process_query_model.return_value = {"results": [], "is_cached": False}

        url = f"/api/environments/{self.team.id}/query/"
        # `_mark_explicit_date_boundaries` reads `dateRange` off any query, so the kind is incidental.
        # It only has to be one core owns, or this test drags a product's runners back into core's inputs.
        payload = {
            "query": {
                "kind": "TracesQuery",
                "dateRange": {"date_from": "2026-07-02T00:00:00Z", "date_to": date_to},
            }
        }
        if is_mcp_client:
            self.client.post(url, payload, HTTP_X_POSTHOG_CLIENT="mcp")
        else:
            self.client.post(url, payload)

        executed_query = mock_process_query_model.call_args.args[1]
        self.assertEqual(bool(executed_query.dateRange.explicitDate), expected_explicit)


def _latest_log_comment_for_team(team_id: int) -> dict:
    sync_execute("SYSTEM FLUSH LOGS")
    rows = sync_execute(
        "SELECT log_comment FROM system.query_log "
        "WHERE JSONExtractInt(log_comment, 'team_id') = %(team_id)s "
        "AND type = 'QueryFinish' "
        "ORDER BY event_time DESC LIMIT 1",
        {"team_id": team_id},
    )
    assert rows, f"No query_log entry found for team {team_id}"
    return json.loads(rows[0][0])


class TestMcpProductTaggingEndToEnd(ClickhouseTestMixin, APIBaseTest):
    """End-to-end tests that an MCP request to the /query endpoint ends up tagged as
    product=mcp in `system.query_log` — *unless* a more specific product was set somewhere
    along the way, in which case MCP must not override it."""

    ENDPOINT = "query"

    def _get_log_comment_for_team(self) -> dict:
        return _latest_log_comment_for_team(self.team.pk)

    def test_mcp_request_falls_back_to_mcp_when_kind_and_scene_unmapped(self):
        # Raw HogQLQuery has query_type="hogql_query" (not a NodeKind value) and no scene,
        # so the fallback chain reaches the source=mcp branch and tags product=mcp.
        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT 1"}},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        self.assertEqual(response.status_code, 200)
        comment = self._get_log_comment_for_team()
        self.assertEqual(comment["source"], "mcp")
        self.assertEqual(comment["product"], Product.MCP.value)

    def test_mcp_request_with_kind_uses_kind_product_not_mcp(self):
        # EventsQuery → product_analytics via kind_fallback_tags. The mcp source fallback
        # must not override the kind-based attribution.
        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "EventsQuery", "select": ["event"]}},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        self.assertEqual(response.status_code, 200)
        comment = self._get_log_comment_for_team()
        self.assertEqual(comment["source"], "mcp")
        self.assertEqual(comment["product"], Product.PRODUCT_ANALYTICS.value)

    def test_mcp_request_with_inferred_product_keeps_inferred_product(self):
        # `tags.scene="SQLEditor"` → product=warehouse via SCENE_TO_TAGS.
        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "SELECT 1",
                    "tags": {"scene": "SQLEditor"},
                }
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        self.assertEqual(response.status_code, 200)
        comment = self._get_log_comment_for_team()
        self.assertEqual(comment["source"], "mcp")
        self.assertEqual(comment["product"], Product.WAREHOUSE.value)

    def test_non_mcp_request_does_not_set_product_to_mcp(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT 1"}},
        )

        self.assertEqual(response.status_code, 200)
        comment = self._get_log_comment_for_team()
        self.assertNotEqual(comment.get("source"), "mcp")
        self.assertNotEqual(comment.get("product"), Product.MCP.value)


class TestQueryProductTag(ClickhouseTestMixin, APIBaseTest):
    def _post_with_product_key(self, product_key: str):
        return self.client.post(
            f"/api/environments/{self.team.id}/query/",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "SELECT 1",
                    "tags": {"scene": "Settings", "productKey": product_key, "name": "product_tag_test"},
                }
            },
        )

    def test_unknown_product_key_runs_the_query_untagged(self):
        response = self._post_with_product_key("not_a_product")

        self.assertEqual(response.status_code, 200, response.content)
        comment = _latest_log_comment_for_team(self.team.pk)
        self.assertEqual(comment.get("name"), "product_tag_test")
        self.assertNotEqual(comment.get("product"), "not_a_product")

    def test_known_product_key_is_tagged(self):
        response = self._post_with_product_key(Product.LLM_ANALYTICS.value)

        self.assertEqual(response.status_code, 200, response.content)
        comment = _latest_log_comment_for_team(self.team.pk)
        self.assertEqual(comment["product"], Product.LLM_ANALYTICS.value)


class TestQueryCostHeaders(ClickhouseTestMixin, APIBaseTest):
    def _personal_key_headers(self) -> dict[str, str]:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="cost headers", user=self.user, secure_value=hash_key_value(value), scopes=["query:read"]
        )
        return {"Authorization": f"Bearer {value}"}

    @parameterized.expand([("api_key", True), ("session", False)])
    def test_only_api_key_query_responses_carry_cost_headers(self, _name, api_key):
        response = self.client.post(
            f"/api/projects/{self.team.id}/query/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT 1"}},
            format="json",
            headers=self._personal_key_headers() if api_key else {},
        )
        assert response.status_code == 200, response.content
        assert ("X-PostHog-Query-Bytes-Read" in response) is api_key
        if api_key:
            assert int(response["X-PostHog-Query-Bytes-Read"]) >= 0
            assert int(response["X-PostHog-Query-Budget-Remaining-Bytes"]) > 0

    def test_async_query_status_carries_the_cost_once_complete(self):
        query_status = QueryStatus(
            id="q1", team_id=self.team.id, complete=True, bytes_read=1234, budget_remaining_bytes=99
        )
        with patch("posthog.api.query.get_query_status", return_value=query_status):
            response = self.client.get(f"/api/projects/{self.team.id}/query/q1/", headers=self._personal_key_headers())
        assert response.status_code == 200
        assert response["X-PostHog-Query-Bytes-Read"] == "1234"
        assert response["X-PostHog-Query-Budget-Remaining-Bytes"] == "99"

    def test_budget_429_is_not_captured_as_an_error(self):
        with (
            patch("posthog.api.query.process_query_model", side_effect=APIQueriesBudgetExceeded(wait=5)),
            patch("posthog.api.query.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/query/",
                {"query": {"kind": "HogQLQuery", "query": "SELECT 1"}},
                format="json",
                headers=self._personal_key_headers(),
            )
        assert response.status_code == 429
        assert response["Retry-After"] == "5"
        assert not mock_capture.called


class TestTracingQueryStatusRetrieval(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def _retrieve_a_userless_span_run(self, headers: dict[str, str] | None = None, params: str = ""):
        # A plain HogQL read carries no tracing label when enqueued. The worker runs it userless, the way
        # it runs a project secret key's query, so only what the run read can gate the result.
        QueryStatusManager("q1", self.team.id).store_query_status(QueryStatus(id="q1", team_id=self.team.id))
        query_json = {"kind": "HogQLQuery", "query": "select name from posthog.trace_spans"}
        with patch("posthog.hogql.query.sync_execute", return_value=([], [("name", "String")])):
            execute_process_query(self.team.id, None, "q1", query_json, LimitContext.QUERY_ASYNC)
        return self.client.get(f"/api/projects/{self.team.id}/query/q1/{params}", headers=headers or {})

    def _retrieve(
        self,
        headers: dict[str, str] | None = None,
        params: str = "",
        labels: list[str] | None = None,
        insight_id: int | None = None,
    ):
        query_status = QueryStatus(
            id="q1",
            team_id=self.team.id,
            complete=True,
            labels=labels if labels is not None else ["tracing-spans"],
            insight_id=insight_id,
        )
        with patch("posthog.api.query.get_query_status", return_value=query_status):
            return self.client.get(f"/api/projects/{self.team.id}/query/q1/{params}", headers=headers or {})

    def test_a_span_result_is_not_readable_through_a_share_link(self):
        AccessControl.objects.create(resource="tracing", team=self.team, access_level="viewer")
        share = SharingConfiguration.objects.create(team=self.team, enabled=True)
        self.client.logout()
        assert (
            self._retrieve_a_userless_span_run(params=f"?sharing_access_token={share.access_token}").status_code == 403
        )

    @parameterized.expand([("none", 403), ("viewer", 200)])
    def test_a_span_result_is_readable_only_with_tracing_access(self, access_level: str, expected: int):
        AccessControl.objects.create(resource="tracing", team=self.team, access_level=access_level)
        assert self._retrieve_a_userless_span_run().status_code == expected

    def test_a_scoped_key_needs_the_tracing_scope_to_read_spans_through_an_insight(self):
        AccessControl.objects.create(resource="tracing", team=self.team, access_level="viewer")
        insight = Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataVisualizationNode",
                "source": {"kind": "HogQLQuery", "query": "select name from posthog.trace_spans"},
            },
        )

        def read_insight(scopes: list[str], refresh: str):
            value = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label=",".join(scopes), user=self.user, secure_value=hash_key_value(value), scopes=scopes
            )
            with patch("posthog.hogql.query.sync_execute", return_value=([["GET /api"]], [("name", "String")])):
                return self.client.get(
                    f"/api/projects/{self.team.id}/insights/{insight.id}/?refresh={refresh}",
                    headers={"Authorization": f"Bearer {value}"},
                )

        allowed = read_insight(["insight:read", "tracing:read"], "blocking")
        assert "GET /api" in allowed.content.decode(), allowed.content
        # The scoped key without `tracing:read` must not get the span rows, fresh or from the cache just warmed.
        for refresh in ("false", "blocking"):
            denied = read_insight(["insight:read"], refresh)
            assert "GET /api" not in denied.content.decode(), (refresh, denied.content)

    @parameterized.expand([(["query:read"], False), (["query:read", "tracing:read"], True)])
    def test_a_span_query_needs_the_tracing_scope(self, scopes: list[str], allowed: bool):
        AccessControl.objects.create(resource="tracing", team=self.team, access_level="viewer")
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="spans", user=self.user, secure_value=hash_key_value(value), scopes=scopes)
        with patch("posthog.hogql.query.sync_execute", return_value=([], [("name", "String")])):
            response = self.client.post(
                f"/api/projects/{self.team.id}/query/",
                {"query": {"kind": "HogQLQuery", "query": "select name from posthog.trace_spans"}},
                format="json",
                headers={"Authorization": f"Bearer {value}"},
            )
        assert (response.status_code == 200) is allowed, response.content
        if not allowed:
            assert "posthog.trace_spans" in response.json()["detail"]

    @parameterized.expand([(["query:read"], False), (["query:read", "tracing:read"], True)])
    def test_an_async_span_query_runs_with_the_keys_tracing_scope(self, scopes: list[str], allowed: bool):
        AccessControl.objects.create(resource="tracing", team=self.team, access_level="viewer")
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="spans", user=self.user, secure_value=hash_key_value(value), scopes=scopes)
        with (
            patch("posthog.hogql.query.sync_execute", return_value=([], [("name", "String")])),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/query/",
                {
                    "query": {"kind": "HogQLQuery", "query": "select name from posthog.trace_spans"},
                    "refresh": "force_async",
                },
                format="json",
                headers={"Authorization": f"Bearer {value}"},
            )
        assert response.status_code == 202, response.content

        query_status = get_query_status(self.team.id, response.json()["query_status"]["id"])

        assert query_status.complete and query_status.error is not allowed
        if not allowed:
            assert "posthog.trace_spans" in (query_status.error_message or "")

    @parameterized.expand(
        [
            ("logs", "none", 403),
            ("logs", "viewer", 200),
            ("tracing", "none", 403),
            ("metrics", "none", 403),
        ]
    )
    def test_a_sql_result_over_product_tables_needs_product_access(
        self, resource: str, access_level: str, expected: int
    ):
        AccessControl.objects.create(resource=resource, team=self.team, access_level=access_level)
        response = self._retrieve(labels=[f"{PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX}{resource}"])
        assert response.status_code == expected

    @parameterized.expand(
        [
            # A member's run of the shared insight isn't the share's own result.
            ("product_result_of_the_shared_insight", "product", True, 403),
            ("own_share_result_of_the_shared_insight", "own_share", True, 200),
            ("product_result_of_another_insight", "product", False, 403),
            ("unlabelled_result_of_another_share", "none", False, 403),
            ("result_this_share_computed", "own_share", False, 200),
        ]
    )
    def test_a_share_link_reads_only_its_own_results(
        self, _name: str, labels_kind: str, same_insight: bool, expected: int
    ):
        insight = Insight.objects.create(team=self.team)
        share = SharingConfiguration.objects.create(team=self.team, insight=insight, enabled=True)
        labels = {
            "product": [f"{PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX}logs"],
            "none": [],
            "own_share": [f"{SHARED_LINK_QUERY_STATUS_LABEL_PREFIX}{share.pk}"],
        }[labels_kind]
        self.client.logout()
        response = self._retrieve(
            params=f"?sharing_access_token={share.access_token}",
            labels=labels,
            insight_id=insight.pk if same_insight else None,
        )
        assert response.status_code == expected

    @parameterized.expand(
        [("insight_still_on_the_dashboard", True, 200), ("insight_removed_from_the_dashboard", False, 403)]
    )
    def test_a_dashboard_share_reads_its_result_only_while_the_insight_is_on_it(
        self, _name: str, keep_tile: bool, expected: int
    ):
        dashboard = Dashboard.objects.create(team=self.team)
        insight = Insight.objects.create(team=self.team)
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        share = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        if not keep_tile:
            tile.delete()
        self.client.logout()
        response = self._retrieve(
            params=f"?sharing_access_token={share.access_token}",
            labels=[f"{SHARED_LINK_QUERY_STATUS_LABEL_PREFIX}{share.pk}"],
            insight_id=insight.pk,
        )
        assert response.status_code == expected

    def test_a_member_cannot_read_a_result_a_share_link_computed(self):
        share = SharingConfiguration.objects.create(team=self.team, enabled=True)
        labels = [
            f"{SHARED_LINK_QUERY_STATUS_LABEL_PREFIX}{share.pk}",
            *(f"{PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX}{resource}" for resource in ("logs", "metrics", "tracing")),
        ]
        assert self._retrieve(labels=labels).status_code == 403

    def test_a_member_with_no_product_access_reads_their_own_result(self):
        for resource in ("logs", "tracing", "metrics"):
            AccessControl.objects.create(resource=resource, team=self.team, access_level="none")
        labels = [f"{PRODUCT_ACCESS_QUERY_STATUS_LABEL_PREFIX}{NO_PRODUCT_ACCESS_LABEL_VALUE}"]
        assert self._retrieve(labels=labels).status_code == 200

    @parameterized.expand([("none", 403), ("viewer", 200)])
    def test_a_result_without_product_labels_needs_every_product(self, access_level: str, expected: int):
        AccessControl.objects.create(resource="logs", team=self.team, access_level=access_level)
        assert self._retrieve(labels=[]).status_code == expected

    @parameterized.expand([(["query:read"], 403), (["query:read", "tracing:read"], 200)])
    def test_a_span_result_needs_the_tracing_scope(self, scopes: list[str], expected: int):
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="spans", user=self.user, secure_value=hash_key_value(value), scopes=scopes)
        assert self._retrieve_a_userless_span_run({"Authorization": f"Bearer {value}"}).status_code == expected
