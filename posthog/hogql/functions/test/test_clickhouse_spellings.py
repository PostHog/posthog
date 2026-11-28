import datetime

from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.hogql.errors import QueryError
from posthog.hogql.query import execute_hogql_query

# `concat` keeps an unparseable date string non-constant: the printer runs constant date strings
# through the strict parse for index use, which raises instead of returning NULL.
SPELLING_CASES: list[tuple[str, object]] = [
    ("SHA256('x')", "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"),
    ("sipHash64('x')", 6982149393400456965),
    ("toUnixTimestamp64Micro(toDateTime64('2026-01-01 00:00:00', 6, 'UTC'))", 1767225600000000),
    ("toUnixTimestamp64Milli(toDateTime64('2026-01-01 00:00:00', 3, 'UTC') + toIntervalMillisecond(5))", 1767225600005),
    ("arraySort(topKIf(5)(number, number > 0))", [1, 2]),
    ("arraySort(groupArrayArray([number]))", [0, 1, 2]),
    ("toUnixTimestamp(parseDateTimeBestEffortOrNull(concat('2026-01-02 ', '03:04:05'), 'UTC'))", 1767323045),
    ("isNull(parseDateTimeBestEffortOrNull(concat('not a ', 'date')))", 1),
    ("isNull(parseDateTime64BestEffortOrNull(concat('not a ', 'date')))", 1),
    ("isNull(parseDateTime64BestEffort(concat('not a ', 'date')))", 1),
    ("isNull(toDateTimeOrNull(concat('not a ', 'date')))", 1),
    ("isNull(toDateOrNull('not a date'))", 1),
    ("toDateOrNull(toDateTime('2026-01-02 03:04:05', 'UTC'))", datetime.date(2026, 1, 2)),
    ("toHour(toTimezone(toDateTime('2026-01-02 03:04:05', 'UTC'), 'Asia/Tokyo'))", 12),
    ("toUnixTimestamp(toStartOfFiveMinute(toDateTime('2026-01-02 03:04:05', 'UTC')))", 1767322800),
    ("trimBoth('  x  ')", "x"),
    ("leftUTF8('äbc', 2)", "äb"),
    ("rightUTF8('abç', 2)", "bç"),
]


class TestClickHouseSpellings(BaseTest):
    def test_spellings_execute(self):
        select = ", ".join(expression for expression, _ in SPELLING_CASES)
        response = execute_hogql_query(f"SELECT {select} FROM numbers(3)", self.team)

        assert len(response.results) == 1
        for (expression, expected), actual in zip(SPELLING_CASES, response.results[0]):
            assert actual == expected, f"{expression}: expected {expected!r}, got {actual!r}"

    @parameterized.expand(
        [
            ("toInt32(1)",),
            ("toUInt8(1)",),
            ("toInt32OrZero('1')",),
            ("quantileExactIf(0.5)(number, number > 0)",),
        ]
    )
    def test_deliberately_excluded_spellings_stay_unsupported(self, expression: str) -> None:
        with self.assertRaisesRegex(QueryError, "Unsupported function call"):
            execute_hogql_query(f"SELECT {expression} FROM numbers(3)", self.team)
