import struct
import hashlib

from posthog.test.base import BaseTest, ClickhouseTestMixin

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.transforms.handwritten_sha1 import rewrite_handwritten_sha1
from posthog.hogql.visitor import clear_locations

MESSAGE = "concat('flag-key.', toString(number)) AS message"

ROTATE_LEFT_1 = "bitOr(bitAnd(bitShiftLeft({x}, 1), 4294967295), bitShiftRight({x}, 31))"
SCHEDULE_WORD = ROTATE_LEFT_1.format(x="bitXor(bitXor(w[t - 3], w[t - 8]), bitXor(w[t - 14], w[t - 16]))")

ROUND = """[
    bitAnd(
        bitOr(bitAnd(bitShiftLeft(v[1], 5), 4294967295), bitShiftRight(v[1], 27))
        + multiIf(
            t < 20, bitOr(bitAnd(v[2], v[3]), bitAnd(bitXor(v[2], 4294967295), v[4])),
            t < 40, bitXor(bitXor(v[2], v[3]), v[4]),
            t < 60, bitOr(bitOr(bitAnd(v[2], v[3]), bitAnd(v[2], v[4])), bitAnd(v[3], v[4])),
            bitXor(bitXor(v[2], v[3]), v[4]))
        + v[5]
        + multiIf(t < 20, {k1}, t < 40, 1859775393, t < 60, 2400959708, 3395469782)
        + block[t + 1],
        4294967295),
    v[1],
    bitOr(bitAnd(bitShiftLeft(v[2], 30), 4294967295), bitShiftRight(v[2], 2)),
    v[3],
    v[4]
]"""


def spec_sha1_query(message: str = MESSAGE, k1: int = 1518500249) -> str:
    return f"""
    SELECT message, (digest[1] * 268435456 + bitShiftRight(digest[2], 4)) / 1152921504606846975 AS bucket
    FROM (
        SELECT *, arrayFold(
            (state, block) -> arrayMap(
                (h, x) -> bitAnd(h + x, 4294967295),
                state,
                arrayFold((v, t) -> {ROUND.format(k1=k1)}, range(80), state)),
            arrayMap(
                b -> arrayFold((w, t) -> arrayPushBack(w, {SCHEDULE_WORD}), range(17, 81), arraySlice(words, 16 * b + 1, 16)),
                range(intDiv(length(words), 16))),
            [assumeNotNull(toInt(1732584193)), assumeNotNull(toInt(4023233417)), assumeNotNull(toInt(2562383102)),
             assumeNotNull(toInt(271733878)), assumeNotNull(toInt(3285377520))]
        ) AS digest
        FROM (
            SELECT *, arrayMap(
                j -> padded[4 * j + 1] * 16777216 + padded[4 * j + 2] * 65536 + padded[4 * j + 3] * 256 + padded[4 * j + 4],
                range(intDiv(length(padded), 4))) AS words
            FROM (
                SELECT *, arrayConcat(
                    arrayMap(i -> assumeNotNull(toInt(ascii(substring(message, i, 1)))), range(1, length(message) + 1)),
                    [assumeNotNull(toInt(128))],
                    arrayWithConstant((119 - length(message) % 64) % 64, assumeNotNull(toInt(0))),
                    arrayMap(k -> assumeNotNull(toInt(bitAnd(bitShiftRight(length(message) * 8, 56 - 8 * k), 255))), range(8))
                ) AS padded
                FROM (SELECT {message} FROM numbers(3))
            )
        )
    )
    """


def _digest_alias(query: ast.SelectQuery) -> ast.Alias:
    assert query.select_from is not None and isinstance(query.select_from.table, ast.SelectQuery)
    return next(
        expr for expr in query.select_from.table.select if isinstance(expr, ast.Alias) and expr.alias == "digest"
    )


def _sha1_bucket(message: str) -> float:
    words = struct.unpack(">5I", hashlib.sha1(message.encode()).digest())
    return float(words[0] * 268435456 + (words[1] >> 4)) / float(1152921504606846975)


class TestHandwrittenSha1Rewrite(SimpleTestCase):
    def test_spec_sha1_chain_becomes_native_sha1(self):
        query = parse_select(spec_sha1_query())
        assert isinstance(query, ast.SelectQuery)

        rewrite_handwritten_sha1(query)

        expected = parse_expr(
            "["
            + ", ".join(
                f"assumeNotNull(toInt(reinterpretAsUInt32(reverse(unhex(substring(sha1(message), {offset}, 8))))))"
                for offset in (1, 9, 17, 25, 33)
            )
            + "]"
        )
        assert clear_locations(_digest_alias(query).expr) == clear_locations(expected)

    @parameterized.expand(
        [
            ("round_constant_differs_from_the_spec", spec_sha1_query(k1=1518500248)),
            ("input_can_be_null", spec_sha1_query(message="toString(number) AS message")),
        ]
    )
    def test_query_that_is_not_provably_sha1_is_unchanged(self, _name: str, hogql: str):
        query = parse_select(hogql)
        original = clear_locations(parse_select(hogql))

        rewrite_handwritten_sha1(query)

        assert clear_locations(query) == original


class TestHandwrittenSha1Query(ClickhouseTestMixin, BaseTest):
    def test_rewritten_query_returns_sha1_buckets(self):
        response = execute_hogql_query(spec_sha1_query(), team=self.team)

        assert response.clickhouse is not None
        assert "SHA1(" in response.clickhouse
        assert "1732584193" not in response.clickhouse
        assert response.results == [(f"flag-key.{n}", _sha1_bucket(f"flag-key.{n}")) for n in range(3)]
