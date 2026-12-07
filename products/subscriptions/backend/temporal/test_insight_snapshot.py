import json
import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from posthog.hogql.transforms.whole_document_use import may_calculate_on_whole_document

from posthog.caching.insight_result import InsightResult

from products.subscriptions.backend.temporal.insight_snapshot import (
    _execute_and_serialize_insight_query,
    _has_comparison_enabled,
    _serialize_insight_result,
    build_insight_delivery_snapshot,
)


def _build_insight_result(**overrides) -> InsightResult:
    base: dict = {
        "result": [],
        "columns": [],
        "types": [],
        "last_refresh": dt.datetime(2026, 4, 20, tzinfo=dt.UTC),
        "is_cached": False,
        "timezone": "UTC",
        "has_more": False,
        "resolved_date_range": None,
        "query_status": None,
        "cache_key": None,
        "cache_target_age": None,
        "next_allowed_client_refresh": None,
        "hogql": None,
    }
    base.update(overrides)
    return InsightResult(**base)


@pytest.mark.parametrize(
    "query_json,expected",
    [
        (None, False),
        ("not a dict", False),
        ({}, False),
        ({"source": {"kind": "TrendsQuery"}}, False),
        ({"source": {"kind": "TrendsQuery", "compareFilter": None}}, False),
        ({"source": {"kind": "TrendsQuery", "compareFilter": {}}}, False),
        ({"source": {"kind": "TrendsQuery", "compareFilter": {"compare": False}}}, False),
        ({"source": {"kind": "TrendsQuery", "compareFilter": {"compare": True}}}, True),
        ({"source": {"kind": "TrendsQuery", "compareFilter": {"compare": True, "compare_to": "-7d"}}}, True),
        # bare query object (no DataVisualizationNode wrapper)
        ({"kind": "TrendsQuery", "compareFilter": {"compare": True}}, True),
        ({"kind": "TrendsQuery", "compareFilter": {"compare": False}}, False),
        # non-dict compareFilter should not crash
        ({"source": {"kind": "TrendsQuery", "compareFilter": "broken"}}, False),
    ],
)
def test_has_comparison_enabled(query_json, expected):
    assert _has_comparison_enabled(query_json) is expected


def test_serialize_insight_result_non_finite_floats_become_null():
    result = _build_insight_result(
        result=[
            [float("nan"), 1.0, float("inf")],
            ["Final: $pageview", 0, 0.0, float("nan")],
        ],
        columns=["a", "b", "c", "d"],
        types=["float", "float", "float", "float"],
    )

    serialized = _serialize_insight_result(result)

    reparsed = json.loads(json.dumps(serialized))
    assert reparsed["result"] == [
        [None, 1.0, None],
        ["Final: $pageview", 0, 0.0, None],
    ]


def test_serialize_insight_result_strips_null_bytes():
    # Regression witness: ClickHouse result strings can carry NUL (\x00). Django's JSONField
    # serializes it to a unicode escape that Postgres text/jsonb reject, failing the whole
    # subscription delivery write. The NUL must be stripped while the rest of the string survives.
    result = _build_insight_result(
        # A Map(String, …) column deserializes to a dict, so NUL can land in a key too.
        result=[["Success?\x00 Yes: Env", {"la\x00bel": "val\x00ue"}], ["\x00leading", "trailing\x00"]],
        columns=["label\x00", "value"],
        types=["String", "String"],
    )

    serialized = _serialize_insight_result(result)

    # Round-trip through stdlib json (what JSONField uses) must not raise and must be NUL-free.
    reparsed = json.loads(json.dumps(serialized))
    assert reparsed["result"] == [["Success? Yes: Env", {"label": "value"}], ["leading", "trailing"]]
    assert reparsed["columns"] == ["label", "value"]
    assert "\x00" not in json.dumps(serialized)


def test_serialize_insight_result_handles_decimal_and_date():
    # Regression witness: orjson raises on Decimal without a default= hook, and stdlib json
    # raises on bare date. Both used to live on the ClickHouse result path for revenue /
    # analytics queries.
    result = _build_insight_result(
        result=[[Decimal("1.5"), dt.date(2026, 4, 20)]],
        columns=["revenue", "day"],
        types=["Decimal(10,2)", "Date"],
    )

    serialized = _serialize_insight_result(result)

    reparsed = json.loads(json.dumps(serialized))
    assert reparsed["result"] == [["1.5", "2026-04-20"]]


@pytest.mark.parametrize("source", [None, {"kind": "EventsQuery", "after": "-24h"}])
def test_event_snapshot_accepts_a_nullable_source(source: dict | None) -> None:
    query = {"kind": "EventsQuery", "source": source}
    insight = MagicMock(id=1, short_id="sample", name="Activity", description="")
    insight.get_effective_query.return_value = query
    with (
        patch("products.subscriptions.backend.temporal.insight_snapshot._default_query_hash", return_value="hash"),
        patch(
            "products.subscriptions.backend.temporal.insight_snapshot._execute_and_serialize_insight_query",
            return_value={"query_results": {"result": []}},
        ),
    ):
        snapshot = build_insight_delivery_snapshot(
            insight=insight, team=MagicMock(), dashboard=None, tile=None, user=None
        )

    assert snapshot["query_date_range"] == {"date_from": "-24h", "date_to": "now"}


@pytest.mark.parametrize(
    "query,expected",
    [
        ({"kind": "InsightVizNode", "source": {"kind": "TrendsQuery", "interval": "week"}}, "week"),
        ({"kind": "InsightVizNode", "source": {"kind": "TrendsQuery"}}, "day"),
        ({"kind": "InsightVizNode", "source": {"kind": "StickinessQuery", "interval": "day"}}, None),
    ],
)
def test_snapshot_records_the_effective_interval_of_time_series(query: dict, expected: str | None) -> None:
    insight = MagicMock(id=1, short_id="sample", name="Signups", description="")
    insight.get_effective_query.return_value = query
    with (
        patch("products.subscriptions.backend.temporal.insight_snapshot._default_query_hash", return_value="hash"),
        patch(
            "products.subscriptions.backend.temporal.insight_snapshot._execute_and_serialize_insight_query",
            return_value={"query_results": {"result": []}},
        ),
    ):
        snapshot = build_insight_delivery_snapshot(
            insight=insight, team=MagicMock(), dashboard=None, tile=None, user=None
        )

    assert snapshot.get("interval") == expected


def test_snapshot_calculation_may_calculate_on_the_whole_properties_column() -> None:
    exempt: list[bool] = []

    def calculate(*args: Any, **kwargs: Any) -> InsightResult:
        exempt.append(may_calculate_on_whole_document())
        return _build_insight_result()

    with (
        patch("products.subscriptions.backend.temporal.insight_snapshot.assert_creator_can_run"),
        patch(
            "products.subscriptions.backend.temporal.insight_snapshot.calculate_for_query_based_insight",
            side_effect=calculate,
        ),
    ):
        _execute_and_serialize_insight_query(
            insight=MagicMock(id=1), team=MagicMock(id=1), dashboard=None, user=None, query_json={"kind": "HogQLQuery"}
        )

    assert exempt == [True]
