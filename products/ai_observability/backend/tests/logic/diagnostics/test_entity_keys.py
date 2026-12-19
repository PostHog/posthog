import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from products.ai_observability.backend.logic.diagnostics.entity_keys import (
    MalformedEntityKeyError,
    checked_entity_key,
    entity_key,
    keyed_in,
)

MESSAGE = 'Tool "lookup" failed at 100% load:\nCaché inválida ✗ / retry? ' * 40


class TestEntityKeys(ClickhouseTestMixin, BaseTest):
    def test_clickhouse_matches_a_text_by_the_key_python_hands_out(self) -> None:
        key = entity_key(MESSAGE)
        query = parse_select(
            "SELECT {matches}, {misses}",
            placeholders={
                "matches": keyed_in(ast.Constant(value=MESSAGE), [key]),
                "misses": keyed_in(ast.Constant(value=MESSAGE + " "), [key]),
            },
        )

        response = execute_hogql_query(query=query, team=self.team)

        assert response.results == [(1, 0)]
        assert MESSAGE[:10] not in key
        assert checked_entity_key(key) == key


@parameterized.expand(
    [
        ("empty", ""),
        ("too short", "0123456789abcde"),
        ("uppercase", "0123456789ABCDEF"),
        ("path traversal", "../../users/@me1"),
        ("too long", "0123456789abcdef0"),
    ]
)
def test_a_key_the_lists_never_hand_out_is_malformed(_name: str, key: str) -> None:
    with pytest.raises(MalformedEntityKeyError):
        checked_entity_key(key)
