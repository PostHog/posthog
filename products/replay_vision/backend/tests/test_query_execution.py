from types import SimpleNamespace
from typing import Any

from unittest.mock import patch

from django.test import SimpleTestCase

from posthog.hogql import ast

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import Product, get_query_tags, reset_query_tags, tag_queries
from posthog.clickhouse.workload import Workload

from products.replay_vision.backend.queries.execution import run_query


class TestRunQuery(SimpleTestCase):
    def tearDown(self) -> None:
        reset_query_tags()

    def test_tags_reach_the_query_and_leave_the_thread_as_they_were(self) -> None:
        tag_queries(scanner_id="outer-scanner")
        seen: dict[str, Any] = {}

        def execute(**kwargs: Any) -> SimpleNamespace:
            tags = get_query_tags()
            seen.update(product=tags.product, scanner_id=tags.scanner_id, workload=kwargs["workload"])
            return SimpleNamespace(results=None)

        with patch("products.replay_vision.backend.queries.execution.execute_hogql_query", side_effect=execute):
            rows = run_query(
                ast.SelectQuery(select=[ast.Constant(value=1)]),
                team=SimpleNamespace(pk=1),  # type: ignore[arg-type]
                query_type="ReplayVisionTestQuery",
                workload=Workload.OFFLINE,
                ch_user=ClickHouseUser.REPLAY_VISION,
                scanner_id="inner-scanner",
            )

        assert rows == []
        assert seen == {"product": Product.REPLAY_VISION, "scanner_id": "inner-scanner", "workload": Workload.OFFLINE}
        assert (get_query_tags().product, get_query_tags().scanner_id) == (None, "outer-scanner")
