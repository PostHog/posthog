from clickhouse_connect.driver.exceptions import (
    DatabaseError as HttpClientDatabaseError,
    OperationalError as HttpClientOperationalError,
    StreamFailureError as HttpClientStreamFailureError,
)
from clickhouse_driver.errors import (
    Error as ClickHouseDriverError,
    ServerException,
    UnknownTypeError,
)
from parameterized import parameterized

from posthog.errors import (
    BAD_GET_FALLBACK_MESSAGE,
    CH_TRANSIENT_ERRORS,
    CLICKHOUSE_ERROR_CODE_LOOKUP,
    S3_ACCESS_DENIED_MESSAGE,
    CHQueryErrorBadGet,
    CHQueryErrorCannotParseBool,
    CHQueryErrorCannotParseUuid,
    CHQueryErrorInvalidBase64Decode,
    CHQueryErrorInvalidJoinOnExpression,
    CHQueryErrorMalformedCsvRow,
    CHQueryErrorNotImplemented,
    CHQueryErrorQueryWasCancelled,
    CHQueryErrorS3FileChangedDuringRead,
    CHQueryErrorUnknownIdentifier,
    CHQueryErrorUnknownType,
    ExposedCHQueryError,
    InternalCHQueryError,
    QueryErrorCategory,
    classify_query_error,
    clickhouse_error_message,
    clickhouse_error_type,
    error_code_from_type,
    internal_ch_error_user_message,
    look_up_clickhouse_error_code_meta,
    sanitize_clickhouse_query_error,
    wrap_clickhouse_query_error,
)
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded, ClickHouseUDFTimeOut

HTTP_CLIENT_URL = "https://clickhouse.example.com:8443"
_TRUNCATED_PARQUET_READ = (
    "Attempt to read after eof: (in file/uri example-bucket/dlt/team_1_stripe/subscription__query_a/"
    "_ph_partition_key=2026-w14/part-00000-c000.snappy.parquet): While executing ParquetV3BlockInputFormat: "
    "While executing ReadFromObjectStorage"
)
UDF_POOL_TIMEOUT = (
    "User defined function 'aggregate_funnel_array_v13' failed. Command: 'v13/aggregate_funnel', Arguments: [3]. "
    "Original error: Code: 159. DB::Exception: Pipe read timeout exceeded 10000 milliseconds. (TIMEOUT_EXCEEDED)"
)


def _http_client_response(code: int, detail: str, name: str) -> str:
    return f"Code: {code}. DB::Exception: {detail} ({name}) (version 25.8.1.1 (official build))"


def _http_client_error(code: int, detail: str, name: str) -> HttpClientDatabaseError:
    return HttpClientDatabaseError(
        f"Received ClickHouse exception, code: {code}, server response: "
        f"{_http_client_response(code, detail, name)} (for url {HTTP_CLIENT_URL})"
    )


class TestWrapClickhouseQueryError:
    @parameterized.expand([("with_detail", "private diagnostic"), ("without_detail", None)])
    def test_every_clickhouse_code_has_public_guidance(self, _case: str, detail: str | None) -> None:
        for code in (*CLICKHOUSE_ERROR_CODE_LOOKUP, 999999, None):
            raw = ServerException(detail, code=code, nested=ServerException("private nested detail"))
            wrapped = wrap_clickhouse_query_error(raw)
            message = clickhouse_error_message(wrapped) if isinstance(wrapped, ClickHouseDriverError) else str(wrapped)
            status_message = internal_ch_error_user_message(error_code_from_type(raw))

            assert message and "private" not in message, code
            assert status_message and "private" not in status_message, code
            if isinstance(wrapped, ExposedCHQueryError):
                assert "private" not in wrapped.message, code
                assert wrapped.nested is None, code

    @parameterized.expand(
        [
            (
                "arithmetic",
                "Illegal types DateTime64(6, 'UTC') and String of arguments of function plus",
                "`plus` cannot combine DateTime64 and String here. Check the types on both sides of the expression.",
            ),
            (
                "comparison",
                "Illegal types of arguments (`Array(UInt8)`, `UInt8`) of function `greater`",
                "The > operator cannot compare Array(UInt8) and UInt8. Use compatible types on both sides of the comparison.",
            ),
            (
                "comparison_with_type_parameters",
                "Illegal types of arguments (`Tuple(private_field String)`, `DateTime64(3, 'UTC')`) of function `lessOrEquals`",
                "The <= operator cannot compare Tuple and DateTime64. Use compatible types on both sides of the comparison.",
            ),
            (
                "aggregate",
                "Illegal type String of argument for aggregate function sum",
                "`sum` cannot use an argument of type String here. Check the argument order and cast it to a supported type.",
            ),
            (
                "date_argument",
                "A value of illegal type was provided as 2nd argument 'startdate' to function 'dateDiff'. "
                "Expected: Date[32] or DateTime[64], got: UInt8",
                "The 2nd argument to `dateDiff` has type UInt8. Use a date or date-time value.",
            ),
            (
                "date_argument_with_type_parameters",
                "A value of illegal type was provided as 2nd argument 'startdate' to function 'dateDiff'. "
                "Expected: Date[32] or DateTime[64], got: Array(Date)",
                "The 2nd argument to `dateDiff` has type Array. Use a date or date-time value.",
            ),
            (
                "validated_argument",
                "A value of illegal type was provided as 1st argument 'private_arg' to function 'trimBoth'. "
                "Expected: String or FixedString, got: Date32",
                "The 1st argument to `trim` has type Date32. Convert it to String or FixedString.",
            ),
            (
                "validated_argument_with_unlisted_expected_type",
                "A value of illegal type was provided as 1st argument 'private_arg' to function 'arrayStringConcat'. "
                "Expected: Enum8('private' = 1), got: String",
                "The 1st argument to `arrayStringConcat` has type String. Convert it to a type the function accepts.",
            ),
            (
                "validated_argument_with_type_parameters",
                "A value of illegal type was provided as 1st argument 'private_arg' to function 'trimBoth'. "
                "Expected: String or FixedString, got: Array(String)",
                "Check the argument types for `trim`. Cast each argument to a type the function accepts.",
            ),
        ]
    )
    def test_argument_type_error_identifies_the_expression(self, _case: str, diagnostic: str, expected: str) -> None:
        raw = ServerException(f"DB::Exception: {diagnostic}: In scope SELECT private_expression", code=43)
        assert str(wrap_clickhouse_query_error(raw)) == expected

    @parameterized.expand([(": while executing",), (": While processing",), (". While processing",)])
    def test_throw_if_preserves_the_message_and_drops_the_expression(self, separator: str) -> None:
        raw = ServerException(
            f"DB::Exception: Check the input date{separator} expression (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)", code=395
        )
        assert str(wrap_clickhouse_query_error(raw)) == "Check the input date"

    @parameterized.expand(
        [
            ("Illegal type Secretthing of argument of function privateFn",),
            ("Unexpected argument: In scope SELECT 'Illegal type String of argument of function length'",),
            (
                "A value of illegal type was provided as 1st argument 'private_arg' to function 'privateFn'. "
                "Expected: String, got: Int64",
            ),
        ]
    )
    def test_unrecognized_type_and_function_use_fixed_guidance(self, diagnostic: str) -> None:
        raw = ServerException(f"DB::Exception: {diagnostic}", code=43)
        assert str(wrap_clickhouse_query_error(raw)) == CLICKHOUSE_ERROR_CODE_LOOKUP[43].user_safe

    def test_unknown_code_preserves_only_its_driver_number(self) -> None:
        error = InternalCHQueryError("private diagnostic", code=999999, code_name="caller_supplied")
        assert error_code_from_type(error) == "clickhouse_999999"
        assert clickhouse_error_message(error) == (
            "ClickHouse couldn't complete this query. Contact support and include the error code 999999."
        )

    @parameterized.expand(
        [
            (
                "head_request_403",
                "Code: 499. DB::Exception: Failed to get object info: No response body.. HTTP response code: 403: "
                "while reading exports/part-0.parquet: The table structure cannot be extracted from a Parquet format "
                "file. (S3_ERROR)",
            ),
            (
                "head_request_401",
                "Code: 499. DB::Exception: Failed to get object info: No response body.. HTTP response code: 401: "
                "while reading exports/part-0.csv: The table structure cannot be extracted from a CSV format "
                "file. Please check your AWS credentials. (S3_ERROR)",
            ),
            (
                "get_request_access_denied",
                "Code: 499. DB::Exception: Access Denied: while reading key: exports/part-0.parquet, "
                "from bucket: example-bucket. (S3_ERROR)",
            ),
        ]
    )
    def test_s3_access_denied_is_exposed_and_not_retried(self, _name: str, raw_message: str) -> None:
        raw = ServerException(raw_message, code=499)

        wrapped = wrap_clickhouse_query_error(raw)

        assert isinstance(wrapped, ExposedCHQueryError)
        assert not isinstance(wrapped, CH_TRANSIENT_ERRORS)
        assert str(wrapped) == S3_ACCESS_DENIED_MESSAGE
        # PostHog's own bucket can deny too, so the denial still counts against the query SLO.
        assert classify_query_error(wrapped) == QueryErrorCategory.ERROR
        assert internal_ch_error_user_message(error_code_from_type(wrapped)) == S3_ACCESS_DENIED_MESSAGE

    @parameterized.expand(
        [
            ("native_driver", ServerException(f"Code: 32. DB::Exception: {_TRUNCATED_PARQUET_READ}", code=32)),
            ("http_client", _http_client_error(32, _TRUNCATED_PARQUET_READ, "ATTEMPT_TO_READ_AFTER_EOF")),
        ]
    )
    def test_truncated_parquet_read_is_a_retryable_file_change(self, _name: str, raw: Exception) -> None:
        wrapped = wrap_clickhouse_query_error(raw)

        assert isinstance(wrapped, CHQueryErrorS3FileChangedDuringRead)
        assert isinstance(wrapped, CH_TRANSIENT_ERRORS)
        assert str(wrapped) == CHQueryErrorS3FileChangedDuringRead.public_message
        assert "subscription__query_a" not in str(wrapped)
        assert error_code_from_type(wrapped) == CHQueryErrorS3FileChangedDuringRead.public_code

    def test_read_after_eof_while_parsing_a_value_is_not_a_file_change(self) -> None:
        raw = ServerException(
            "Code: 32. DB::Exception: Attempt to read after eof: Cannot parse IntervalDay from String, because value "
            "is too short: In scope SELECT toIntervalDay(x) FROM s3('https://example-bucket.s3.amazonaws.com/"
            "model__query_1/**.parquet', 'Parquet')",
            code=32,
        )

        wrapped = wrap_clickhouse_query_error(raw)

        assert not isinstance(wrapped, CHQueryErrorS3FileChangedDuringRead)
        assert not isinstance(wrapped, CH_TRANSIENT_ERRORS)
        assert error_code_from_type(wrapped) == "attempt_to_read_after_eof"

    def test_s3_list_denial_keeps_the_generic_s3_error(self) -> None:
        raw = ServerException(
            "Code: 499. DB::Exception: Could not list objects in bucket 'example-bucket' with prefix 'exports/', "
            "S3 exception: `AccessDenied`, message: 'Access Denied'. (S3_ERROR)",
            code=499,
        )

        wrapped = wrap_clickhouse_query_error(raw)

        assert not isinstance(wrapped, ExposedCHQueryError)
        assert isinstance(wrapped, CH_TRANSIENT_ERRORS)

    def test_unregistered_status_code_is_not_displayed_as_a_clickhouse_error(self) -> None:
        assert internal_ch_error_user_message("other_database_error") is None
        assert internal_ch_error_user_message("clickhouse_private") is None
        assert internal_ch_error_user_message(None) is None

    @parameterized.expand(
        [
            (44, "ILLEGAL_COLUMN"),
            (50, "UNKNOWN_TYPE"),
            (59, "ILLEGAL_TYPE_OF_COLUMN_FOR_FILTER"),
            (80, "INCORRECT_QUERY"),
            (122, "INCOMPATIBLE_COLUMNS"),
            (174, "CYCLIC_ALIASES"),
            (207, "AMBIGUOUS_IDENTIFIER"),
            (211, "EMPTY_QUERY"),
            (264, "INCOMPATIBLE_TYPE_OF_JOIN"),
            (352, "AMBIGUOUS_COLUMN_NAME"),
            (377, "ILLEGAL_SYNTAX_FOR_DATA_TYPE"),
            (703, "INVALID_IDENTIFIER"),
        ]
    )
    def test_user_error_codes_wrap_as_exposed_error(self, code: int, name: str) -> None:
        err = ServerException(f"DB::Exception: {name}", code=code)

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, ExposedCHQueryError)
        assert look_up_clickhouse_error_code_meta(err).get_category() == QueryErrorCategory.USER_ERROR

    @parameterized.expand(
        [
            (
                6,
                "CANNOT_PARSE_TEXT",
                "Cannot parse a value as the requested type. Check your input formats and type conversions.",
            ),
            (
                20,
                "NUMBER_OF_COLUMNS_DOESNT_MATCH",
                "The number of columns doesn't match. Make sure both sides of an IN, and each part of a UNION, "
                "have the same number of columns.",
            ),
            (
                27,
                "CANNOT_PARSE_INPUT_ASSERTION_FAILED",
                "Cannot parse a value in the expected format. Check the format of your data and your type conversions.",
            ),
            (38, "CANNOT_PARSE_DATE", "Cannot parse a date. Check your date values and their format."),
            (41, "CANNOT_PARSE_DATETIME", "Cannot parse a date and time. Check your datetime values and their format."),
            (
                69,
                "ARGUMENT_OUT_OF_BOUND",
                "A function argument is outside its allowed range. Check its bounds and the values passed to it.",
            ),
            (
                70,
                "CANNOT_CONVERT_TYPE",
                "Cannot convert one type to another in the query. Check the types in your comparisons and IN clauses.",
            ),
            (
                72,
                "CANNOT_PARSE_NUMBER",
                "Cannot parse a number. Check for non-numeric values in your type conversions.",
            ),
            (
                121,
                "UNSUPPORTED_JOIN_KEYS",
                "Unsupported JOIN keys. Check the expressions and types used to join your tables.",
            ),
            (
                124,
                "INCORRECT_ELEMENT_OF_SET",
                "An element of an IN set is invalid. Make sure each tuple in the IN list has the same number "
                "of elements as the left side, and that each element is a constant.",
            ),
            (
                125,
                "INCORRECT_RESULT_OF_SCALAR_SUBQUERY",
                "A scalar subquery returned more than one row, or an empty result that cannot be nullable. "
                "Make sure the subquery returns a single value.",
            ),
            (
                128,
                "TOO_LARGE_ARRAY_SIZE",
                "An array has an invalid or unsupported size. Check array lengths and reduce the number of elements.",
            ),
            (
                130,
                "CANNOT_READ_ARRAY_FROM_TEXT",
                "Cannot parse an array. Check the format of the values converted to arrays.",
            ),
            (
                190,
                "SIZES_OF_ARRAYS_DONT_MATCH",
                "Array sizes do not match. Make sure arrays used together have the same number of elements.",
            ),
            (
                206,
                "ALIAS_REQUIRED",
                "A subquery or table function in a JOIN needs an alias. Add one, for example JOIN (SELECT ...) AS sub.",
            ),
            (376, "CANNOT_PARSE_UUID", "Cannot parse a UUID. Check the format of the values converted to UUIDs."),
            (
                403,
                "INVALID_JOIN_ON_EXPRESSION",
                "Invalid JOIN ON expression. Check that the condition uses supported comparisons between the joined tables.",
            ),
            (
                407,
                "DECIMAL_OVERFLOW",
                "A decimal result exceeds its precision. Use a wider decimal type before the calculation.",
            ),
            (
                427,
                "CANNOT_COMPILE_REGEXP",
                "Cannot compile the regular expression. Check RE2 syntax, escaping, and the number of capturing groups.",
            ),
            (
                440,
                "INVALID_LIMIT_EXPRESSION",
                "Invalid LIMIT or OFFSET expression. Use a constant number in the supported range.",
            ),
            (467, "CANNOT_PARSE_BOOL", "Cannot parse a boolean. Check for values other than true, false, 1, or 0."),
            (
                475,
                "INVALID_WITH_FILL_EXPRESSION",
                "Invalid WITH FILL expression. FROM and TO must be constants of the same type as the column you "
                "order by. STEP must be a number, or an interval such as INTERVAL 1 DAY for date and time columns.",
            ),
            (
                491,
                "UNACCEPTABLE_URL",
                "PostHog can't read from this storage host. Check the files URL pattern on the table points at "
                "S3, Google Cloud Storage, Cloudflare R2, or Azure Blob Storage.",
            ),
            (675, "CANNOT_PARSE_IPV4", "Cannot parse an IPv4 address. Check the format of your IP addresses."),
            (676, "CANNOT_PARSE_IPV6", "Cannot parse an IPv6 address. Check the format of your IP addresses."),
            (
                691,
                "UNKNOWN_ELEMENT_OF_ENUM",
                "A value is not a member of the enum. Check the allowed values of the enum type.",
            ),
        ]
    )
    def test_fixed_message_codes_hide_raw_clickhouse_text(self, code: int, name: str, message: str) -> None:
        raw_message = (
            f"DB::Exception: {name}: cannot convert 'private-row-value'. "
            "While processing SELECT * FROM s3('https://example.com/private.parquet?token=fake-signed-token', "
            "'fake-access-key', 'fake-secret-key') SETTINGS custom_setting='fake-setting-secret'. "
            "Received from private-host.example.com:9000. Stack trace: private-stack-frame"
        )
        err = ServerException(raw_message, code=code, nested=ServerException("fake-nested-secret", code=1000))

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, ExposedCHQueryError)
        assert str(wrapped) == message
        assert wrapped.message == message
        assert wrapped.code == code
        assert wrapped.code_name == name.lower()
        assert wrapped.nested is None
        assert look_up_clickhouse_error_code_meta(err).get_category() == QueryErrorCategory.USER_ERROR

    @parameterized.expand(
        [
            (376, CHQueryErrorCannotParseUuid),
            (403, CHQueryErrorInvalidJoinOnExpression),
            (467, CHQueryErrorCannotParseBool),
        ]
    )
    def test_fixed_messages_preserve_importable_exception_types(
        self, code: int, error_type: type[ExposedCHQueryError]
    ) -> None:
        wrapped = wrap_clickhouse_query_error(ServerException("private-row-value", code=code))

        assert isinstance(wrapped, error_type)

    def test_bad_get_exposes_type_names_without_clickhouse_context(self) -> None:
        err = ServerException(
            "DB::Exception: Bad get: has Float64, requested UInt64. "
            "While processing private-row-value. Stack trace: private-stack-frame",
            code=170,
            nested=ServerException("fake-nested-secret", code=1000),
        )

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, CHQueryErrorBadGet)
        assert str(wrapped) == (
            "A value in the query has the wrong type: got Float64, expected UInt64. "
            "Check function parameters and type conversions."
        )
        assert "private" not in wrapped.message
        assert wrapped.code == 170
        assert wrapped.code_name == "bad_get"
        assert wrapped.nested is None
        assert look_up_clickhouse_error_code_meta(err).get_category() == QueryErrorCategory.USER_ERROR

    @parameterized.expand(
        [
            (
                "aggregate_state",
                "AggregateFunction(argMin, Nullable(String), DateTime64(6, 'UTC'))",
                "This query returns a column of type `AggregateFunction`, "
                "which PostHog can't send back in results. The column holds a stored aggregate state. Wrap it in the "
                "matching -Merge function, for example `argMinMerge(column)`, to get the final value.",
            ),
            (
                "mixed_value_types",
                "Variant(Int64, UInt64)",
                "This query returns a column of type `Variant`, which PostHog can't send back in "
                "results. The column mixes value types. This usually comes from `UNION ALL` branches, `coalesce()` "
                "or `ifNull()` arguments, or `if()` branches that return different types. Make them return one "
                "type, for example with `toString()` or `toFloat()`.",
            ),
            (
                "enum_with_labels",
                "Enum8('private' = 1)",
                "This query returns a column of type `unsupported`, which PostHog can't send back in results. "
                "Convert the column to a basic type such as a string, number, or date, or leave it out of the results.",
            ),
            (
                "other_type",
                "JSON",
                "This query returns a column of type `JSON`, which PostHog can't send back in results. Convert the "
                "column to a basic type such as a string, number, or date, or leave it out of the results.",
            ),
        ]
    )
    def test_unreadable_result_type_names_the_fix_for_its_type(
        self, _name: str, column_type: str, expected_message: str
    ) -> None:
        wrapped = wrap_clickhouse_query_error(UnknownTypeError(f"Unknown type {column_type}"))

        assert isinstance(wrapped, CHQueryErrorUnknownType)
        assert wrapped.code_name == "unknown_type"
        assert str(wrapped) == expected_message

    def test_bad_get_hides_unrecognized_raw_message(self) -> None:
        err = ServerException(
            "DB::Exception: Bad get: has privatevalue, requested UInt64. While processing private-query-context.",
            code=170,
        )

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, CHQueryErrorBadGet)
        assert str(wrapped) == BAD_GET_FALLBACK_MESSAGE
        assert "private" not in wrapped.message

    @parameterized.expand(
        [
            (
                "with_row_and_file",
                "DB::Exception: Expected end of line: (at row 115622)\n: Row 115621: private-row-value "
                "(in file/uri example-bucket/data/export.csv): While executing CSVRowInputFormat. "
                "Stack trace: private-stack-frame",
                "A row in a CSV file backing this table is malformed at row 115622. "
                "Check that row for unescaped quotes, a wrong delimiter, or a different number of columns.",
            ),
            (
                "with_file_uri_text_in_row",
                "DB::Exception: Expected end of line: (at row 7)\n: Row 6: (in file/uri private-row-value) "
                "(in file/uri example-bucket/data/export.csv): While executing CSVRowInputFormat.",
                "A row in a CSV file backing this table is malformed at row 7. "
                "Check that row for unescaped quotes, a wrong delimiter, or a different number of columns.",
            ),
            (
                "without_location",
                "DB::Exception: Expected end of line: private-row-value",
                "A row in a CSV file backing this table is malformed. "
                "Check that row for unescaped quotes, a wrong delimiter, or a different number of columns.",
            ),
        ]
    )
    def test_malformed_csv_row_is_exposed_without_row_contents(self, _name: str, raw: str, expected: str) -> None:
        wrapped = wrap_clickhouse_query_error(
            ServerException(raw, code=117, nested=ServerException("fake-nested-secret", code=1000))
        )

        assert isinstance(wrapped, CHQueryErrorMalformedCsvRow)
        assert str(wrapped) == expected
        assert "private" not in wrapped.message
        assert wrapped.code == 117
        assert wrapped.code_name == "malformed_csv_row"
        assert wrapped.nested is None

    @parameterized.expand(
        [
            (
                "native_client",
                ServerException(
                    "DB::Exception: Invalid base64Decode value (private-token-value), cannot be decoded: "
                    "while executing 'FUNCTION base64Decode(private-property) -> base64Decode(private-property) "
                    "String : 3'. Stack trace: private-stack-frame",
                    code=117,
                    nested=ServerException("private nested detail", code=1000),
                ),
            ),
            (
                "http_client",
                _http_client_error(
                    117,
                    "Invalid base64Decode value (private-token-value), cannot be decoded: "
                    "while executing 'FUNCTION base64Decode(private-property)'",
                    "INCORRECT_DATA",
                ),
            ),
        ]
    )
    def test_invalid_base64_decode_is_a_user_error_without_the_value(self, _name: str, raw: Exception) -> None:
        wrapped = wrap_clickhouse_query_error(raw)

        assert isinstance(wrapped, CHQueryErrorInvalidBase64Decode)
        assert wrapped.message == (
            "A value passed to `base64Decode` isn't valid base64. Check that it has `=` padding and only base64 "
            "characters. For URL-safe base64, replace `-` with `+` and `_` with `/` first. To get an empty string "
            "for invalid values instead, use `tryBase64Decode`."
        )
        assert "private" not in wrapped.message
        assert wrapped.code == 117
        assert wrapped.code_name == "invalid_base64_decode"
        assert wrapped.nested is None
        assert classify_query_error(raw) == QueryErrorCategory.USER_ERROR
        assert classify_query_error(wrapped) == QueryErrorCategory.USER_ERROR

    @parameterized.expand(
        [
            (
                "function_name_in_query_context",
                "DB::Exception: Cannot parse input: expected '\"' before: private-row-value: "
                "while executing 'FUNCTION base64Decode(private-property)'",
            ),
            (
                "phrase_in_a_query_literal",
                "DB::Exception: Cannot parse input: expected '\"' before: private-row-value: "
                "while executing 'FUNCTION concat('DB::Exception: Invalid base64Decode value (', private-property)'",
            ),
        ]
    )
    def test_incorrect_data_that_is_not_a_base64_failure_stays_internal(self, _name: str, message: str) -> None:
        raw = ServerException(message, code=117)

        wrapped = wrap_clickhouse_query_error(raw)

        assert isinstance(wrapped, InternalCHQueryError)
        assert not isinstance(wrapped, ExposedCHQueryError)
        assert classify_query_error(raw) == QueryErrorCategory.ERROR

    @parameterized.expand(
        [
            # NETWORK_ERROR (210) is a genuine server-side fault and must not be exposed.
            (210, "NETWORK_ERROR"),
            # SYNTAX_ERROR (62) stays internal: HogQL validates syntax first, so a raw CH syntax error
            # signals a PostHog SQL-generation bug that belongs in error tracking.
            (62, "SYNTAX_ERROR"),
            # NOT_FOUND_COLUMN_IN_BLOCK (10) comes from SQL that PostHog generates, so the user cannot fix it.
            (10, "NOT_FOUND_COLUMN_IN_BLOCK"),
            (115, "UNKNOWN_SETTING"),
            (497, "ACCESS_DENIED"),
            (499, "S3_ERROR"),
            (516, "AUTHENTICATION_FAILED"),
            # POSTGRESQL_CONNECTION_FAILURE (614) can name a database host in its raw message.
            (614, "POSTGRESQL_CONNECTION_FAILURE"),
            (1000, "POCO_EXCEPTION"),
            (1001, "STD_EXCEPTION"),
            (9999, "FUTURE_ERROR"),
        ]
    )
    def test_codes_stay_internal(self, code: int, name: str) -> None:
        err = ServerException(f"DB::Exception: {name}", code=code)

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, InternalCHQueryError)
        assert not isinstance(wrapped, ExposedCHQueryError)

    @parameterized.expand(
        [
            (
                "correlated_subquery_with_remote_table",
                "Correlated subqueries are not supported with remote tables.",
                "A subquery refers to a column of the outer query, which ClickHouse doesn't support here. "
                "Rewrite it as a JOIN, or move the filter into the outer query.",
            ),
            (
                "correlated_subquery_in_in_function",
                "Correlated subqueries are not supported as IN function arguments yet, but found in expression: "
                "globalIn(private_column, _subquery_1)",
                "A subquery refers to a column of the outer query, which ClickHouse doesn't support here. "
                "Rewrite it as a JOIN, or move the filter into the outer query.",
            ),
            (
                "cannot_decorrelate",
                "Cannot decorrelate query, because 'Window' step is not supported.",
                "A subquery refers to a column of the outer query, which ClickHouse doesn't support here. "
                "Rewrite it as a JOIN, or move the filter into the outer query.",
            ),
            (
                "range_offset_frame",
                "The RANGE OFFSET frame for 'private_type' ORDER BY column is not implemented.",
                "A window frame with RANGE and an offset doesn't work with the type of this ORDER BY column. "
                "Use a ROWS frame, or change the type of the ORDER BY column.",
            ),
            (
                "unquoted_uuid",
                "Conversion between numeric types and UUID is not supported. Probably the passed UUID is unquoted.",
                "A number is being converted to a UUID, which ClickHouse doesn't support. "
                "Put the UUID value in quotes.",
            ),
        ]
    )
    def test_not_implemented_exposes_user_caused_shapes_with_fixed_message(
        self, _name: str, shape: str, message: str
    ) -> None:
        raw_message = (
            f"DB::Exception: {shape} In query SELECT private_column FROM private_table WHERE token = "
            "'fake-signed-token'. Received from private-host.example.com:9000. Stack trace: private-stack-frame"
        )
        err = ServerException(raw_message, code=48, nested=ServerException("fake-nested-secret", code=1000))

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, CHQueryErrorNotImplemented)
        assert str(wrapped) == message
        assert wrapped.message == message
        assert wrapped.code == 48
        assert wrapped.code_name == "not_implemented"
        assert wrapped.nested is None

    @parameterized.expand(
        [
            (
                "decimal_scales",
                "Conditional functions with different Decimal scales: 'Decimal(18, 2)' and 'Decimal(18, 10)'.",
            ),
            (
                "insert_into_nothing",
                "Cannot insert element into Nothing: In scope SELECT private_column FROM private_table.",
            ),
            ("unsupported_method_on_function", "Method structureEquals is not supported for FunctionNode."),
            (
                "plan_header_mismatch",
                "Current query is not supported yet, because can't find '__table1.private_column' in current header.",
            ),
        ]
    )
    def test_other_not_implemented_shapes_stay_internal(self, _name: str, raw_message: str) -> None:
        err = ServerException(f"DB::Exception: {raw_message} Stack trace: private-stack-frame", code=48)

        wrapped = wrap_clickhouse_query_error(err)

        assert isinstance(wrapped, InternalCHQueryError)
        assert not isinstance(wrapped, ExposedCHQueryError)
        assert look_up_clickhouse_error_code_meta(err).get_category() == QueryErrorCategory.ERROR

    @parameterized.expand(
        [
            (
                "correlated_subquery",
                "Correlated subqueries are not supported with remote tables.",
                QueryErrorCategory.USER_ERROR,
            ),
            (
                "range_offset_frame",
                "The RANGE OFFSET frame for 'private_type' ORDER BY column is not implemented.",
                QueryErrorCategory.USER_ERROR,
            ),
            ("decimal_scales", "Conditional functions with different Decimal scales.", QueryErrorCategory.ERROR),
            ("insert_into_nothing", "Cannot insert element into Nothing.", QueryErrorCategory.ERROR),
        ]
    )
    def test_not_implemented_category_follows_the_message_shape(
        self, _name: str, shape: str, category: QueryErrorCategory
    ) -> None:
        raw = ServerException(f"DB::Exception: {shape} Stack trace: private-stack-frame", code=48)

        assert classify_query_error(raw) == category
        assert classify_query_error(wrap_clickhouse_query_error(raw)) == category

    @parameterized.expand(
        [
            (
                "cancelled",
                _http_client_error(394, "Query was cancelled.", "QUERY_WAS_CANCELLED"),
                CHQueryErrorQueryWasCancelled,
                QueryErrorCategory.CANCELLED,
            ),
            (
                "cancelled_on_retried_request",
                HttpClientOperationalError(str(_http_client_error(394, "Query was cancelled.", "QUERY_WAS_CANCELLED"))),
                CHQueryErrorQueryWasCancelled,
                QueryErrorCategory.CANCELLED,
            ),
            (
                "cancelled_mid_stream",
                HttpClientStreamFailureError(_http_client_response(394, "Query was cancelled.", "QUERY_WAS_CANCELLED")),
                CHQueryErrorQueryWasCancelled,
                QueryErrorCategory.CANCELLED,
            ),
            (
                "per_query_memory_limit",
                _http_client_error(
                    241, "Query memory limit exceeded: would use 10.00 GiB, maximum: 9.31 GiB.", "MEMORY_LIMIT_EXCEEDED"
                ),
                ClickHouseQueryMemoryLimitExceeded,
                QueryErrorCategory.QUERY_PERFORMANCE_ERROR,
            ),
            (
                "funnel_udf_timeout",
                _http_client_error(754, UDF_POOL_TIMEOUT, "UDF_EXECUTION_FAILED"),
                ClickHouseUDFTimeOut,
                QueryErrorCategory.QUERY_PERFORMANCE_ERROR,
            ),
            (
                "unknown_identifier",
                _http_client_error(47, "Missing columns: 'privat_column'.", "UNKNOWN_IDENTIFIER"),
                CHQueryErrorUnknownIdentifier,
                QueryErrorCategory.USER_ERROR,
            ),
        ]
    )
    def test_http_client_errors_wrap_like_native_driver_errors(
        self, _name: str, raw: Exception, wrapped_type: type[Exception], category: QueryErrorCategory
    ) -> None:
        wrapped = wrap_clickhouse_query_error(raw)

        assert type(wrapped) is wrapped_type
        assert classify_query_error(raw) == category
        assert classify_query_error(wrapped) == category
        assert HTTP_CLIENT_URL not in str(wrapped)

    @parameterized.expand(
        [
            ("funnel_timeout", f"DB::Exception: {UDF_POOL_TIMEOUT}. (UDF_EXECUTION_FAILED)", True),
            (
                "funnel_timeout_name_only",
                "DB::Exception: User defined function 'aggregate_funnel_v13' failed. (TIMEOUT_EXCEEDED)",
                True,
            ),
            (
                "funnel_script_error",
                "DB::Exception: User defined function 'aggregate_funnel_v13' failed. Exit code 1. (UDF_EXECUTION_FAILED)",
                False,
            ),
            (
                "other_udf_timeout",
                UDF_POOL_TIMEOUT.replace("aggregate_funnel_array_v13", "JSONDropKeysPool"),
                False,
            ),
        ]
    )
    def test_only_a_funnel_udf_with_an_inner_timeout_is_a_timeout(
        self, _name: str, raw_message: str, is_timeout: bool
    ) -> None:
        raw = ServerException(raw_message, code=754)
        wrapped = wrap_clickhouse_query_error(raw)

        if is_timeout:
            assert type(wrapped) is ClickHouseUDFTimeOut
            assert "date range" in str(wrapped)
            expected = QueryErrorCategory.QUERY_PERFORMANCE_ERROR
        else:
            assert type(wrapped).__name__ == "CHQueryErrorUdfExecutionFailed"
            expected = QueryErrorCategory.ERROR
        assert classify_query_error(raw) == expected
        assert classify_query_error(wrapped) == expected

    def test_http_client_cancel_reports_its_clickhouse_type_and_is_not_retried(self) -> None:
        raw = _http_client_error(394, "Query was cancelled.", "QUERY_WAS_CANCELLED")

        assert clickhouse_error_type(raw) == "CHQueryErrorQueryWasCancelled"
        assert not isinstance(wrap_clickhouse_query_error(raw), CH_TRANSIENT_ERRORS)

    @parameterized.expand(
        [
            ("no_code", HttpClientDatabaseError(f"HTTP driver received HTTP status 502 (for url {HTTP_CLIENT_URL})")),
            (
                "errors_hidden",
                HttpClientDatabaseError(f"The ClickHouse server returned an error (for url {HTTP_CLIENT_URL})"),
            ),
        ]
    )
    def test_http_client_errors_without_a_code_pass_through(self, _name: str, raw: Exception) -> None:
        assert wrap_clickhouse_query_error(raw) is raw
        assert classify_query_error(raw) == QueryErrorCategory.ERROR

    @parameterized.expand(
        [
            ("native_server_error", ServerException("Query failed near secret-id", code=62), 62),
            (
                "http_database_error",
                _http_client_error(394, "Query failed near secret-id", "QUERY_WAS_CANCELLED"),
                394,
            ),
            (
                "http_stream_failure",
                HttpClientStreamFailureError(
                    f"Stream failure: Code: 159. DB::Exception: Timeout near secret-id (for url {HTTP_CLIENT_URL})"
                ),
                159,
            ),
            (
                "http_without_code",
                HttpClientDatabaseError(f"HTTP driver failed near secret-id (for url {HTTP_CLIENT_URL})"),
                None,
            ),
            ("generic_exception", RuntimeError("secret-id"), None),
        ]
    )
    def test_sanitize_clickhouse_query_error_strips_details_and_preserves_code(
        self, _name: str, raw: Exception, expected_code: int | None
    ) -> None:
        sanitized = sanitize_clickhouse_query_error(raw)

        assert type(sanitized) is InternalCHQueryError
        assert sanitized.code == expected_code
        assert sanitized.message == "ClickHouse query failed. Retry the operation."
        assert "secret-id" not in str(sanitized)
        assert HTTP_CLIENT_URL not in str(sanitized)
