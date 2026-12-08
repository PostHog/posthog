import datetime as dt
from collections.abc import Sequence

import pytest

import psycopg

from posthog.psycopg_helpers import BINARY_RESULT_ERROR, BinaryResultRefusedError

from products.batch_exports.backend.service import BatchExportEventsModel, BatchExportPersonsModel
from products.batch_exports.backend.temporal.destinations.postgres_batch_export import (
    NON_RETRYABLE_ERROR_TYPES as POSTGRES_NON_RETRYABLE_ERROR_TYPES,
)
from products.batch_exports.backend.temporal.destinations.redshift_batch_export import (
    NON_RETRYABLE_ERROR_TYPES as REDSHIFT_NON_RETRYABLE_ERROR_TYPES,
)
from products.batch_exports.backend.temporal.destinations.s3_batch_export import S3InsertInputs, get_s3_key_from_inputs
from products.batch_exports.backend.temporal.destinations.utils import (
    get_manifest_key,
    get_object_key,
    get_query_timeout,
)
from products.batch_exports.backend.temporal.pipeline.types import BatchExportError, BatchExportResult
from products.batch_exports.backend.temporal.utils import handle_non_retryable_errors


@pytest.mark.parametrize(
    "data_interval_start, data_interval_end, expected_timeout",
    [
        # when no data interval start is provided, we use the max timeout of 6 hours
        (None, dt.datetime(2025, 1, 1, 12, 0, 0), 6 * 60 * 60),
        # when the interval is 1 day we use the max timeout of 6 hours
        (dt.datetime(2025, 1, 1, 0, 0, 0), dt.datetime(2025, 1, 2, 0, 0, 0), 6 * 60 * 60),
        # when the interval is 1 hour we expect the timeout to be 48 minutes (as we multiply the interval by 0.8)
        (dt.datetime(2025, 1, 1, 12, 0, 0), dt.datetime(2025, 1, 1, 13, 0, 0), 48 * 60),
        # when interval is 5 minutes, we expect the timeout to be the minimum timeout of 20 minutes
        (dt.datetime(2025, 1, 1, 12, 0, 0), dt.datetime(2025, 1, 1, 12, 5, 0), 20 * 60),
    ],
)
def test_get_query_timeout(data_interval_start, data_interval_end, expected_timeout):
    assert get_query_timeout(data_interval_start, data_interval_end) == expected_timeout


base_inputs = {"bucket_name": "test", "region": "test", "team_id": 1}


@pytest.mark.parametrize(
    "inputs,expected",
    [
        (
            S3InsertInputs(
                prefix="/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="gzip",
                **base_inputs,  # type: ignore
            ),
            "2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl.gz",
        ),
        (
            S3InsertInputs(
                prefix="",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="brotli",
                **base_inputs,  # type: ignore
            ),
            "2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl.br",
        ),
        (
            S3InsertInputs(
                prefix="my-fancy-prefix",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "my-fancy-prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="/my-fancy-prefix",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "my-fancy-prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="my-fancy-prefix",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="gzip",
                **base_inputs,  # type: ignore
            ),
            "my-fancy-prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl.gz",
        ),
        (
            S3InsertInputs(
                prefix="my-fancy-prefix",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="brotli",
                **base_inputs,  # type: ignore
            ),
            "my-fancy-prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl.br",
        ),
        (
            S3InsertInputs(
                prefix="my-fancy-prefix-with-a-forwardslash/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "my-fancy-prefix-with-a-forwardslash/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="/my-fancy-prefix-with-a-forwardslash/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "my-fancy-prefix-with-a-forwardslash/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="gzip",
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl.gz",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="brotli",
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.jsonl.br",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                file_format="Parquet",
                compression="snappy",
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.parquet.sz",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                file_format="Parquet",
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.parquet",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="gzip",
                file_format="Parquet",
                legacy_parquet_extension=False,
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.parquet",
        ),
        (
            S3InsertInputs(
                prefix="/nested/prefix/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                compression="brotli",
                file_format="Parquet",
                legacy_parquet_extension=False,
                **base_inputs,  # type: ignore
            ),
            "nested/prefix/2023-01-01 00:00:00-2023-01-01 01:00:00.parquet",
        ),
        (
            S3InsertInputs(
                prefix="/",
                data_interval_start="2023-01-01 00:00:00",
                data_interval_end="2023-01-01 01:00:00",
                max_file_size_mb=1,
                **base_inputs,  # type: ignore
            ),
            "2023-01-01 00:00:00-2023-01-01 01:00:00-0.jsonl",
        ),
    ],
)
def test_get_object_key(inputs, expected):
    result = get_object_key(
        prefix=inputs.prefix,
        data_interval_start=inputs.data_interval_start,
        data_interval_end=inputs.data_interval_end,
        batch_export_model=inputs.batch_export_model,
        file_format=inputs.file_format,
        compression=inputs.compression,
        legacy_parquet_extension=inputs.legacy_parquet_extension,
        include_file_number=inputs.max_file_size_mb is not None,
    )
    assert result == expected


@pytest.mark.parametrize(
    "prefix,batch_export_model,expected_prefix",
    [
        ("posthog-{table}/{year}-{month}-{day}/{hour}:{minute}:{second}", None, "posthog-events/2023-01-02/03:04:05"),
        (
            "posthog-{table}/{hour}:{minute}:{second}/{year}-{month}-{day}",
            BatchExportPersonsModel(),
            "posthog-persons/03:04:05/2023-01-02",
        ),
        ("posthog-{table}/{hour}:{minute}:{second}", BatchExportEventsModel(), "posthog-events/03:04:05"),
        ("posthog/{year}-{month}-{day}/{hour}:{minute}:{second}", None, "posthog/2023-01-02/03:04:05"),
        ("{year}-{month}-{day}", BatchExportPersonsModel(), "2023-01-02"),
        ("{{day:2}}/{table:}/{hour}:{minute}", None, "{day:2}/events/03:04"),
        (
            "{start_year}-{start_month}-{start_day}/{start_hour}:{start_minute}:{start_second}",
            None,
            "2022-12-31/02:01:09",
        ),
    ],
)
def test_get_object_key_fills_prefix_template_variables(prefix, batch_export_model, expected_prefix):
    result = get_object_key(
        prefix=prefix,
        data_interval_start="2022-12-31T02:01:09+00:00",
        data_interval_end="2023-01-02T03:04:05+00:00",
        batch_export_model=batch_export_model,
        file_format="JSONLines",
    )

    assert result == f"{expected_prefix}/2022-12-31T02:01:09+00:00-2023-01-02T03:04:05+00:00.jsonl"


@pytest.mark.parametrize(
    "data_interval_start,data_interval_end,expected_name",
    [
        (None, None, "export-2023-01-01T00-00-00Z"),
        ("2023-01-01T00:00:00+00:00", None, "export-2023-01-01T00-00-00Z"),
        (None, "2023-01-01T01:00:00+00:00", "export-2023-01-01T00-00-00Z"),
        (
            "2023-01-01T00:00:00+00:00",
            "2023-01-01T01:00:00+00:00",
            "2023-01-01T00:00:00+00:00-2023-01-01T01:00:00+00:00",
        ),
    ],
)
def test_run_scoped_keys(data_interval_start: str | None, data_interval_end: str | None, expected_name: str) -> None:
    inputs = S3InsertInputs(
        bucket_name="test",
        region="test",
        team_id=1,
        prefix="batch-exports/export-123/run-123",
        data_interval_start=data_interval_start,
        data_interval_end=data_interval_end,
        file_format="Parquet",
        compression="gzip",
        max_file_size_mb=1,
    )
    file_name_prefix = "export-2023-01-01T00-00-00Z"
    assert get_s3_key_from_inputs(inputs, file_number=0, file_name_prefix=file_name_prefix) == (
        f"{inputs.prefix}/{expected_name}-0.parquet.gz"
    )
    assert get_s3_key_from_inputs(inputs, file_number=1, file_name_prefix=file_name_prefix) == (
        f"{inputs.prefix}/{expected_name}-1.parquet.gz"
    )
    assert get_manifest_key(
        inputs.prefix, data_interval_start, data_interval_end, None, file_name_prefix=file_name_prefix
    ) == (f"{inputs.prefix}/{expected_name}_manifest.json")


@pytest.mark.parametrize(
    "non_retryable_error_types",
    [POSTGRES_NON_RETRYABLE_ERROR_TYPES, REDSHIFT_NON_RETRYABLE_ERROR_TYPES],
    ids=["postgres", "redshift"],
)
async def test_only_a_refused_binary_result_ends_the_activity_without_a_retry(
    non_retryable_error_types: Sequence[str],
) -> None:
    @handle_non_retryable_errors(non_retryable_error_types)
    async def insert_activity(error: Exception) -> BatchExportResult:
        raise error

    rollback_error = psycopg.errors.InternalError_("the rollback failed")
    rollback_error.__context__ = BinaryResultRefusedError(BINARY_RESULT_ERROR)
    for error in (BinaryResultRefusedError(BINARY_RESULT_ERROR), rollback_error):
        result = await insert_activity(error)
        assert result.error == BatchExportError(type="BinaryResultRefusedError", message=BINARY_RESULT_ERROR)

    with pytest.raises(psycopg.errors.ProtocolViolation):
        await insert_activity(psycopg.errors.ProtocolViolation("query_wait_timeout"))
