import json
import base64
import datetime as dt

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework.exceptions import ParseError, ValidationError

from posthog.schema import CachedTraceSpansQueryResponse

from posthog.errors import CHQueryErrorTooManyBytes

from products.tracing.backend.presentation.views import SpansViewSet, _serialize_compare_rows


class _FakeRow:
    def __init__(self, value: int) -> None:
        self.value = value

    def model_dump(self) -> dict:
        return {"value": self.value}


class TestSerializeCompareRows(SimpleTestCase):
    @parameterized.expand(
        [
            # None means "no comparison requested" and must stay null; an empty list means
            # "comparison ran, window matched nothing" and must survive as [] — collapsing it
            # to null (the shipped bug) hides that the comparison happened.
            ("not_requested", None, None),
            ("requested_empty_window", [], []),
        ]
    )
    def test_preserves_none_vs_empty(self, _name, compare_rows, expected):
        self.assertEqual(_serialize_compare_rows(compare_rows), expected)

    def test_serializes_rows(self):
        self.assertEqual(_serialize_compare_rows([_FakeRow(1), _FakeRow(2)]), [{"value": 1}, {"value": 2}])


class TestQueryBody(SimpleTestCase):
    @parameterized.expand(
        [
            ("array_body", ["x"]),
            ("string_body", "x"),
            ("array_query", {"query": ["x"]}),
            ("string_query", {"query": "x"}),
        ]
    )
    def test_rejects_non_object(self, _name, data):
        with self.assertRaises(ParseError):
            SpansViewSet._query_body(data)

    @parameterized.expand(
        [
            ("missing", {}, {}),
            ("null", {"query": None}, {}),
            ("object", {"query": {"serviceNames": ["web"]}}, {"serviceNames": ["web"]}),
        ]
    )
    def test_reads_the_query(self, _name, data, expected):
        self.assertEqual(SpansViewSet._query_body(data), expected)

    @parameterized.expand(
        [
            ("status_name", ["Error"]),
            ("boolean", [True]),
            ("not_a_list", 2),
        ]
    )
    def test_rejects_non_integer_status_codes(self, _name, status_codes):
        with self.assertRaises(ValidationError) as ctx:
            SpansViewSet._query_body({"query": {"statusCodes": status_codes}})
        self.assertIn("statusCodes", ctx.exception.detail)

    def test_coerces_numeric_status_codes(self):
        self.assertEqual(SpansViewSet._query_body({"query": {"statusCodes": ["2", 1]}}), {"statusCodes": [2, 1]})


class TestSpanCountErrorHandling(APIBaseTest):
    def test_count_over_byte_cap_returns_400_not_500(self):
        # The count is a bounded pre-flight; exceeding ClickHouse's byte cap must surface as an
        # actionable 400 rather than the opaque 500 the raw CHQueryErrorTooManyBytes would produce.
        with patch(
            "products.tracing.backend.presentation.views.run_count_query",
            side_effect=CHQueryErrorTooManyBytes("too many bytes"),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/tracing/spans/count/",
                {"query": {"dateRange": {"date_from": "-30d"}}},
                format="json",
            )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("narrow", response.json()["detail"].lower())

    def test_count_rejects_a_non_object_query(self):
        # The body reaches the field reads unvalidated, so a non-object query used to raise an
        # AttributeError and surface as a 500.
        response = self.client.post(
            f"/api/projects/{self.team.id}/tracing/spans/count/",
            {"query": ["x"]},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)

    @parameterized.expand([("count", "count/"), ("impact", "impact/")])
    def test_rejects_a_status_name_in_status_codes(self, _name: str, path: str) -> None:
        # A status name reached the pydantic TraceSpansQuery unvalidated and surfaced as a 500.
        response = self.client.post(
            f"/api/projects/{self.team.id}/tracing/spans/{path}",
            {"query": {"statusCodes": ["Error"]}},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["attr"], "statusCodes")
        self.assertIn("2 Error", response.json()["detail"])

    def test_aggregate_rejects_malformed_compare_filter(self):
        # A compareFilter that fails validation must 400, not be swallowed into a 200 with
        # compare: null — otherwise a requested comparison silently disappears.
        response = self.client.post(
            f"/api/projects/{self.team.id}/tracing/spans/aggregate/",
            {"query": {"compareFilter": {"compare": True, "not_a_real_field": 1}}},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)

    @parameterized.expand(
        [
            ("query_string_limit", "post", "query/", {"query": {"limit": "abc"}}),
            ("query_string_prefetch_spans", "post", "query/", {"query": {"prefetchSpans": "abc"}}),
            ("query_negative_prefetch_spans", "post", "query/", {"query": {"prefetchSpans": -5}}),
            ("query_negative_offset", "post", "query/", {"query": {"offset": -1}}),
            ("query_object_include_events", "post", "query/", {"query": {"includeEvents": {}}}),
            ("trace_string_offset", "post", "trace/abcdef/", {"offset": "abc"}),
            ("trace_negative_offset", "post", "trace/abcdef/", {"offset": -1}),
            ("attributes_string_limit", "get", "attributes/", {"limit": "abc"}),
            ("attributes_limit_over_max", "get", "attributes/", {"limit": "1000000"}),
            ("attributes_negative_offset", "get", "attributes/", {"offset": "-1"}),
            ("values_string_offset", "get", "values/", {"key": "http.method", "offset": "abc"}),
            ("values_limit_over_max", "get", "values/", {"key": "http.method", "limit": "101"}),
        ]
    )
    def test_rejects_bad_paging_params(self, _name: str, method: str, path: str, data: dict) -> None:
        url = f"/api/projects/{self.team.id}/tracing/spans/{path}"
        if method == "post":
            response = self.client.post(url, data, format="json")
        else:
            response = self.client.get(url, data)
        self.assertEqual(response.status_code, 400, response.content)

    @parameterized.expand(
        [
            ("attributes", "attributes/", {"search": ""}, "run_attribute_names_query", ([], 0)),
            ("values", "values/", {"key": "http.method", "value": ""}, "run_attribute_values_query", []),
        ]
    )
    def test_accepts_a_blank_search(self, _name: str, path: str, params: dict, runner: str, runner_result) -> None:
        with patch(f"products.tracing.backend.presentation.views.{runner}", return_value=runner_result) as run:
            response = self.client.get(f"/api/projects/{self.team.id}/tracing/spans/{path}", params)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(run.call_args.kwargs["search"], "")


class TestSpanQueryCachedResponse(APIBaseTest):
    @parameterized.expand(
        [
            ("trace_list", False, {"trace_id": "bb"}),
            ("flat_spans", True, {"span_id": "02"}),
        ]
    )
    def test_cursor_from_cached_string_timestamps(self, _name, flat_spans, expected_secondary):
        rows = [
            {
                "trace_id": trace_id,
                "span_id": span_id,
                "timestamp": timestamp,
                "trace_start": timestamp,
                "trace_duration": 1,
            }
            for trace_id, span_id, timestamp in [
                ("aa", "01", "2026-06-02T08:00:00.300000+00:00"),
                ("bb", "02", "2026-06-02T08:00:00.200000+00:00"),
                ("cc", "03", "2026-06-02T08:00:00.100000+00:00"),
            ]
        ]
        now = dt.datetime.now(dt.UTC)
        cached = CachedTraceSpansQueryResponse(
            cache_key="key",
            is_cached=True,
            last_refresh=now,
            next_allowed_client_refresh=now,
            timezone="UTC",
            results=rows,
        )
        with patch("products.tracing.backend.presentation.views.TraceSpansQueryRunner.run", return_value=cached):
            response = self.client.post(
                f"/api/projects/{self.team.id}/tracing/spans/query/",
                {"query": {"limit": 2, "flatSpans": flat_spans}},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        cursor = json.loads(base64.b64decode(response.json()["nextCursor"]))
        self.assertEqual(cursor, {"timestamp": "2026-06-02T08:00:00.200000+00:00", **expected_secondary})
