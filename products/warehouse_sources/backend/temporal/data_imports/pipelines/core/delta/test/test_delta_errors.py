import errno

from django.db import InterfaceError, InternalError, OperationalError
from django.test import override_settings

import deltalake
import psycopg.errors
import botocore.exceptions
from parameterized import parameterized

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    _EREMOTEIO,
    TransientObjectStoreError,
    is_invalid_version_race,
    is_missing_scan_file_race,
    is_offset_overflow_compaction_error,
    is_transient_delta_log_listing_race,
    is_transient_delta_maintenance_error,
    is_transient_maintenance_error,
    is_transient_object_store_error,
    is_transient_parent_snapshot_log_race,
    is_warehouse_bucket_error,
)


def _internal_error_with_cause(cause: BaseException) -> InternalError:
    """Mirrors how Django's DatabaseErrorWrapper re-raises a psycopg error: `raise dj_exc_value ... from exc_value`."""
    error = InternalError("cannot execute SELECT FOR UPDATE in a read-only transaction")
    error.__cause__ = cause
    return error


class TestIsTransientObjectStoreError:
    @parameterized.expand(
        [
            (
                "credential_provider_not_enabled_os_error",
                OSError(
                    "Operation not supported: the credential provider was not enabled: "
                    "no providers in chain provided credentials"
                ),
                True,
            ),
            ("unrelated_os_error", OSError("Permission denied: bucket policy forbids this operation"), False),
            (
                # s3fs wraps a CopyObject/PutObject 5xx as a plain OSError once boto's own retries
                # are exhausted - S3's fixed InternalError message, not a bug in our code.
                "s3_internal_error_os_error",
                OSError("[Errno 121] We encountered an internal error. Please try again."),
                True,
            ),
            (
                # delta-rs's own object_store crate (reqwest/hyper) reports a connection the remote
                # end dropped mid-response this way, already marked "(temporary)" before this
                # classifier runs - a retry against a fresh connection self-heals it.
                "connection_closed_before_message_completed",
                OSError(
                    "Generic IoError error: Unexpected (temporary) at read, context: { url: "
                    "https://example-bucket.oss-us-west-1.aliyuncs.com/_delta_log/00000000000000000002.json, "
                    "called: http_util::Client::send, service: oss, path: "
                    "_delta_log/00000000000000000002.json, range: 0-3460 } => send http request, source: "
                    "error sending request for url (https://example-bucket.oss-us-west-1.aliyuncs.com/"
                    "_delta_log/00000000000000000002.json) => client error (SendRequest) => connection "
                    "closed before message completed"
                ),
                True,
            ),
            (
                # s3fs/aiobotocore's own credential resolution (distinct from delta-rs's Rust
                # object_store crate) can raise this bare, unwrapped — same IMDS/STS blip
                # hitting our own instance-role-authenticated bucket, different client library.
                "bare_no_credentials_error",
                botocore.exceptions.NoCredentialsError(),
                True,
            ),
            (
                # A bare botocore connection failure reaching our own bucket endpoint (e.g.
                # `ensure_bucket_exists`'s `head_bucket` hitting a still-booting local object store) —
                # never an OSError subclass, so only the type check catches it.
                "bare_endpoint_connection_error",
                botocore.exceptions.EndpointConnectionError(endpoint_url="http://objectstorage:19000/data-warehouse"),
                True,
            ),
            (
                # A read timeout never gets s3fs's OSError translation (there's no response to
                # translate), so it reaches here as the raw botocore `HTTPClientError` subclass once
                # s3fs's own retries are exhausted - the same blip `s3/writer.py` already retries on
                # the write path.
                "bare_read_timeout_error",
                botocore.exceptions.ReadTimeoutError(endpoint_url="https://example.com/part-0000.parquet"),
                True,
            ),
            (
                # aiobotocore's session bootstrap (e.g. inside `aget_s3_client`) opens botocore's own
                # bundled endpoints.json before any network call is made - a full fd table fails that
                # local open the same way it fails a socket connect, so it needs the same transient
                # classification as the postgres connect-path EMFILE/ENFILE case.
                "fd_table_full_emfile",
                OSError(errno.EMFILE, "Too many open files"),
                True,
            ),
            (
                "fd_table_full_enfile",
                OSError(errno.ENFILE, "Too many open files in system"),
                True,
            ),
            (
                "s3_service_unavailable_ebusy",
                OSError(errno.EBUSY, "Service Unavailable"),
                True,
            ),
            (
                # A non-AWS S3-compatible provider's own wording for the same InternalError/500
                # response s3fs always maps to this errno (see s3fs/errors.py::translate_boto_error) -
                # the message needle above only catches AWS's fixed text, so this must match by errno.
                "s3_compatible_internal_error_non_aws_wording_eremoteio",
                OSError(_EREMOTEIO, "Please contact the server administrator, oss@service.aliyun.com"),
                True,
            ),
            (
                # A different errno must not be swept up by the fd-exhaustion check.
                "unrelated_os_error_with_errno",
                OSError(errno.ENOENT, "No such file or directory"),
                False,
            ),
            ("unrelated_exception_type", ValueError("some other unrelated failure"), False),
            (
                # s3fs maps every 403 onto the same generic PermissionError
                # (s3fs/errors.py::translate_boto_error), so RequestTimeTooSkewed (the worker's clock
                # drifting from S3's) reaches us with this exact fixed message instead of a real
                # AccessDenied - and clears on its own once the worker's clock resyncs.
                "s3_clock_skew_permission_error",
                PermissionError("The difference between the request time and the current time is too large."),
                True,
            ),
            (
                # S3 omits the usual XML error body on some 5xx responses, so the AWS SDK for C++
                # (pyarrow's S3FileSystem) can't classify the response and reports it as the fixed
                # "UNKNOWN" code instead of a specific, permanent one like AccessDenied.
                "bodyless_5xx_reported_as_unknown",
                OSError(
                    "When reading information for key 'chunk_0.parquet' in bucket 'example-bucket': "
                    "AWS Error UNKNOWN (HTTP status 503) during HeadObject operation: No response body."
                ),
                True,
            ),
            (
                # AWS omits the error body for every HeadObject response regardless of status, so a
                # permanent 403/404 reports the same "UNKNOWN" code as the 5xx case above. Only the
                # status in the message tells them apart, and this one must not be retried.
                "bodyless_4xx_reported_as_unknown_not_transient",
                OSError(
                    "When reading information for key 'chunk_0.parquet' in bucket 'example-bucket': "
                    "AWS Error UNKNOWN (HTTP status 404) during HeadObject operation: No response body."
                ),
                False,
            ),
            (
                # A warehouse bucket backed by Aliyun OSS reports its own 500 as this OSS-specific
                # error shape instead of one of the S3 messages above - matched on the fixed `code`
                # field since OSS's own InternalError `message` text isn't fixed the way S3's is.
                "oss_internal_error",
                OSError(
                    "Generic Unexpected error: Unexpected (temporary) at list, context: { uri: "
                    "https://example-bucket.oss-us-west-1.aliyuncs.com/?list-type=2&prefix=_delta_log/, "
                    "response: Parts { status: 500, service: oss } } => "
                    'OssError { code: "InternalError", message: "Please contact the server administrator, '
                    'oss@service.aliyun.com", request_id: "6AE261CD76EC4B363925E506" }'
                ),
                True,
            ),
            (
                # A different OSS error code sharing the same wrapper shape must not be swept up by
                # the code-field match - only "InternalError" is a transient 5xx.
                "oss_access_denied_not_transient",
                OSError(
                    "Generic Unexpected error: Unexpected at list, context: { uri: "
                    "https://example-bucket.oss-us-west-1.aliyuncs.com/?list-type=2&prefix=_delta_log/ } => "
                    'OssError { code: "AccessDenied", message: "Access denied by bucket policy" }'
                ),
                False,
            ),
            (
                # Table-level operations (vacuum, optimize, commit) wrap the identical underlying
                # object-store error in `DeltaError` instead of a bare `OSError` - the same OSS 500
                # must still classify as transient through that wrapper.
                "oss_internal_error_wrapped_in_delta_error",
                deltalake.exceptions.DeltaError(
                    "Generic error: Unexpected (temporary) at commit, context: { uri: "
                    "https://example-bucket.oss-us-west-1.aliyuncs.com/_delta_log/00000000000000000001.json } => "
                    'OssError { code: "InternalError", message: "Please contact the server administrator, '
                    'oss@service.aliyun.com", request_id: "6AE261CD76EC4B363925E507" }'
                ),
                True,
            ),
            (
                # delta-rs's generic S3 client reaching a non-AWS S3-compatible bucket (e.g. Alibaba
                # OSS, addressed virtual-hosted per s3_proxy.py) never goes through s3fs/botocore, so a
                # dropped connection surfaces as a bare OSError with this fixed OS-level message instead
                # of one of the typed botocore exceptions above.
                "non_aws_endpoint_connection_timed_out",
                OSError(
                    "Generic error: Unexpected (temporary) at stat, context: ... => send http request, "
                    "source: error sending request: client error (SendRequest): connection error: "
                    "Connection timed out (os error 110)"
                ),
                True,
            ),
            (
                # pyarrow's S3FileSystem reports a GetObject body that broke off mid-read under the
                # AWS SDK's client-side INTERNAL_FAILURE code. A fresh read of the same object succeeds.
                "pyarrow_get_object_response_stream_broke",
                OSError(
                    "AWS Error INTERNAL_FAILURE during GetObject operation: "
                    "Failed to flush response stream (eof: 0, bad: 1)"
                ),
                True,
            ),
            # `get_delta_table` re-raises a recognized transient blip as this wrapper (see
            # `_capture_unless_transient`) instead of the original OSError/DeltaError. A caller
            # further up the stack that catches broadly and re-runs this classifier on the caught
            # exception sees the wrapper, not the original — it must still read as transient.
            ("already_wrapped_transient_error", TransientObjectStoreError("Please reduce your request rate"), True),
            (
                # delta-rs prefixes a failed client *construction* with the same "Generic S3 error"
                # text the blips above use, so without the builder-error carve-out this would also
                # match the broad needle and read as transient — but an http:// endpoint without
                # AWS_ALLOW_HTTP fails the identical way on every retry, so it must not.
                "object_store_builder_error_url_scheme_not_allowed",
                OSError(
                    "Generic S3 error: Error performing list request: Error performing GET "
                    "http://objectstorage:19000/data-warehouse?list-type=2&prefix=_delta_log/ "
                    "in 8.225µs - HTTP error: builder error: URL scheme is not allowed"
                ),
                False,
            ),
            (
                # An exhausted `ensure_bucket_exists` HeadBucket 403 retry is deliberately NOT folded
                # in here: under `USE_LOCAL_SETUP` the credentials are operator-configured, so this
                # shape can mean a genuinely broken local setup, not just a boot race. Only
                # `is_transient_maintenance_error` (which has no retry budget to bypass) treats it as
                # transient — see TestIsTransientMaintenanceError.
                "exhausted_head_bucket_forbidden_not_matched_here",
                botocore.exceptions.ClientError({"Error": {"Code": "403"}}, "HeadBucket"),
                False,
            ),
        ]
    )
    def test_classifies_transient_errors(self, _name: str, error: Exception, expected: bool):
        assert is_transient_object_store_error(error) is expected


OWN_BUCKET = "example-warehouse-bucket"

OWN_BUCKET_LIST_FORBIDDEN = (
    "Generic S3 error\n  ↳ Error performing list request\n   ↳ Error performing GET "
    f"https://{OWN_BUCKET}.s3.us-east-1.amazonaws.com/?list-type=2&prefix=dlt%2Fexample_table%2F_delta_log%2F "
    "in 22ms - Server returned non-2xx status code\n    ↳ 403 Forbidden\n     ↳ "
    '<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>AccessDenied</Code><Message>User '
    "arn:aws:iam::111111111111:user/example-user is not authorized to perform s3:ListBucket on resource "
    f'"arn:aws:s3:::{OWN_BUCKET}" because no identity-based policy allows the s3:ListBucket action</Message></Error>'
)

OWN_BUCKET_REDIRECT_WITHOUT_LOCATION = (
    f"Generic S3 error: Error performing GET https://{OWN_BUCKET}.s3.amazonaws.com/?list-type=2"
    "&prefix=dlt%2Fexample_table%2F_delta_log%2F in 15ms - Received redirect without LOCATION, "
    "this normally indicates an incorrectly configured region"
)


class TestIsWarehouseBucketError:
    @parameterized.expand(
        [
            ("own_bucket_list_forbidden", OWN_BUCKET_LIST_FORBIDDEN, True),
            ("own_bucket_redirect_without_location", OWN_BUCKET_REDIRECT_WITHOUT_LOCATION, True),
            # The finalizer sees the Temporal-wrapped text with its newlines turned into spaces.
            ("temporal_wrapped", "NonReportableError: " + OWN_BUCKET_LIST_FORBIDDEN.replace("\n", " "), True),
            (
                "pyarrow_access_denied",
                f"When listing objects under key 'dlt/example_table' in bucket '{OWN_BUCKET}': "
                "AWS Error ACCESS_DENIED during ListObjectsV2 operation: Access Denied",
                True,
            ),
            # An object-storage source reads the customer's bucket, so its denial stays theirs.
            ("customer_bucket", OWN_BUCKET_LIST_FORBIDDEN.replace(OWN_BUCKET, "acme-uploads"), False),
            (
                "customer_bucket_with_our_name_as_suffix",
                OWN_BUCKET_LIST_FORBIDDEN.replace(OWN_BUCKET, f"acme-{OWN_BUCKET}"),
                False,
            ),
            (
                "customer_bucket_with_our_name_as_prefix",
                OWN_BUCKET_LIST_FORBIDDEN.replace(OWN_BUCKET, f"{OWN_BUCKET}-2"),
                False,
            ),
            # Our bucket name alone, outside an object-store error, says nothing about where it failed.
            ("no_object_store_shape", f"Access denied: user is not authorized to read {OWN_BUCKET}", False),
            (
                "own_bucket_builder_error",
                f"Generic S3 error: Error performing list request: Error performing GET http://{OWN_BUCKET}/"
                "?list-type=2 in 8µs - HTTP error: builder error: URL scheme is not allowed",
                False,
            ),
        ]
    )
    @override_settings(DATAWAREHOUSE_BUCKET=OWN_BUCKET, BUCKET_URL=f"s3://{OWN_BUCKET}")
    def test_classifies_warehouse_bucket_errors(self, _name: str, error_text: str, expected: bool):
        assert is_warehouse_bucket_error(error_text) is expected

    @parameterized.expand(
        [
            ("bucket_url_only", "", f"s3://{OWN_BUCKET}/warehouse", True),
            ("bucket_setting_only", OWN_BUCKET, "", True),
            # An unset bucket must not turn into an empty pattern that matches every error.
            ("nothing_configured", "", "", False),
        ]
    )
    def test_reads_the_bucket_from_either_setting(self, _name: str, bucket: str, bucket_url: str, expected: bool):
        with override_settings(DATAWAREHOUSE_BUCKET=bucket, BUCKET_URL=bucket_url):
            assert is_warehouse_bucket_error(OWN_BUCKET_LIST_FORBIDDEN) is expected


class TestIsTransientDeltaMaintenanceError:
    @parameterized.expand(
        [
            # A concurrent optimize/vacuum losing the race on a file scan: safe to skip and retry.
            (
                "optimize_scan_file_not_found",
                deltalake.exceptions.DeltaError(
                    "Failed to parse parquet: Optimize selected-file scan failed while scanning data: "
                    "Object at location .../part-0.parquet not found: 404 Not Found"
                ),
                True,
            ),
            # execute_with_conflict_retry already retries a CommitFailedError, but a still-running
            # concurrent maintenance pass can exhaust that budget too — same race, just losing at
            # commit time instead of during the scan. Covers all three delta-rs conflict-checker
            # variants that share this class of race.
            (
                "compact_commit_conflict_concurrent_delete_read",
                deltalake.exceptions.CommitFailedError(
                    "Commit failed: a concurrent transaction deleted data this operation read."
                ),
                True,
            ),
            (
                "vacuum_commit_conflict_concurrent_append",
                deltalake.exceptions.CommitFailedError("Commit failed: a concurrent transactions added new data."),
                True,
            ),
            (
                "commit_conflict_concurrent_delete_delete",
                deltalake.exceptions.CommitFailedError(
                    "Commit failed: a concurrent transaction deleted the same data your transaction deletes."
                ),
                True,
            ),
            # A commit failure from a metadata/protocol change isn't the same-pass race above — a
            # genuine conflict worth capturing, not silently retried away next pass.
            (
                "commit_conflict_metadata_changed",
                deltalake.exceptions.CommitFailedError("Metadata changed since last commit."),
                False,
            ),
            # A concurrent `reset_table` purging the whole table prefix (a full_refresh sync) out from
            # under a still-running maintenance pass takes `_delta_log` with it, so the vacuum reading
            # the commit history loses a log file mid-read: same race, safe to skip and retry.
            (
                "missing_delta_log_commit_file",
                deltalake.exceptions.DeltaError(
                    "Generic error: Kernel error: File not found: "
                    "dlt/team_1_source_2/table/_delta_log/00000000000000000001.json"
                ),
                True,
            ),
            # The same race can take a checkpoint instead of a commit JSON, surfaced through delta-rs's
            # Arrow/object_store kernel message shape (a plain 404/NoSuchKey GET failure) rather than the
            # older "File not found: ..." shape above — both mean the same thing when scoped to `_delta_log/`.
            (
                "missing_delta_log_checkpoint_object_store_kernel_message",
                deltalake.exceptions.DeltaError(
                    "Kernel error: Arrow error: External: Object at location "
                    "dlt/team_1_source_2/table/_delta_log/00000000000000000099.checkpoint.parquet not found: "
                    "Error performing GET https://s3.example.com/bucket/.../00000000000000000099.checkpoint.parquet "
                    "in 10.9ms - Server returned non-2xx status code: 404 Not Found: NoSuchKey"
                ),
                True,
            ),
            # "not found" outside the log directory must not match, because a data file missing for some
            # other reason is a real failure to capture, not this specific log-commit race.
            ("file_not_found_outside_delta_log", deltalake.exceptions.DeltaError("File not found: some/file"), False),
            # A log-segment contiguity gap or a dangling checkpoint hint must NOT be folded into this
            # classifier even though they are also a purge-vs-concurrent-read race (see
            # TestIsTransientDeltaLogListingRace): this function also backs `is_table_corrupted`, and
            # unlike the single-file "not found" case above, these two shapes are also the signature of a
            # log genuinely left broken by an interrupted repartition swap — which must still be read as
            # corrupt here so it gets revived instead of retried forever.
            (
                "delta_log_gap_not_matched_here",
                deltalake.exceptions.DeltaError(
                    "Kernel error: Generic delta kernel error: Expected contiguous commit files, but found "
                    "gap: ParsedLogPath { ... version: 10, file_type: Commit } -> ParsedLogPath "
                    "{ ... version: 15, file_type: Commit }"
                ),
                False,
            ),
            (
                "delta_log_dangling_checkpoint_hint_not_matched_here",
                deltalake.exceptions.DeltaError(
                    "Kernel error: Invalid Checkpoint: Had a _last_checkpoint hint but didn't find any checkpoints"
                ),
                False,
            ),
            # A reset or repartition swap replaced `_delta_log` under a handle that a prior write (or
            # note_deltalite_commit) had already advanced further: `update_incremental` refuses to apply
            # the now-lower-numbered log as an increment. Same reset-vs-stale-handle race as the missing
            # log file cases above, just surfaced by the kernel's monotonic-version check instead.
            (
                "snapshot_ahead_of_reset_log",
                deltalake.exceptions.DeltaError(
                    "Kernel error: Generic delta kernel error: Unexpected state: the newest version in the "
                    "log 11 is older than the existing snapshot version 15"
                ),
                True,
            ),
            # Other DeltaErrors are real failures (e.g. a genuinely corrupt log) and must still be captured.
            ("unrelated_delta_error", deltalake.exceptions.DeltaError("no protocol found in delta log"), False),
            # Same message shape but not the DeltaError type delta-rs actually raises for it.
            ("wrong_exception_type", RuntimeError("Optimize selected-file scan failed"), False),
        ]
    )
    def test_classifies_transient_delta_maintenance_errors(self, _name: str, error: Exception, expected: bool):
        assert is_transient_delta_maintenance_error(error) is expected


class TestIsTransientDeltaLogListingRace:
    @parameterized.expand(
        [
            # `_purge_s3_prefix_once`'s bulk delete removes a batch of `_delta_log` commit files in no
            # guaranteed order, so a concurrent listing can see a run of them already gone from the
            # middle of the sequence.
            (
                "delta_log_gap_from_concurrent_purge",
                deltalake.exceptions.DeltaError(
                    "Kernel error: Generic delta kernel error: Expected contiguous commit files, but found "
                    "gap: ParsedLogPath { ... version: 10, file_type: Commit } -> ParsedLogPath "
                    "{ ... version: 15, file_type: Commit }"
                ),
                True,
            ),
            # Same race, but the batch happened to take the checkpoint file a `_last_checkpoint` hint
            # still points to.
            (
                "delta_log_dangling_checkpoint_hint_from_concurrent_purge",
                deltalake.exceptions.DeltaError(
                    "Kernel error: Invalid Checkpoint: Had a _last_checkpoint hint but didn't find any checkpoints"
                ),
                True,
            ),
            ("unrelated_delta_error", deltalake.exceptions.DeltaError("no protocol found in delta log"), False),
            ("wrong_exception_type", RuntimeError("Expected contiguous commit files, but found gap"), False),
        ]
    )
    def test_classifies_delta_log_listing_race(self, _name: str, error: Exception, expected: bool):
        assert is_transient_delta_log_listing_race(error) is expected


class TestIsTransientParentSnapshotLogRace:
    @parameterized.expand(
        [
            # The purge removed every commit file in the segment before the rewrite's own first
            # commit landed, which delta-rs raises as TableNotFoundError rather than the plain
            # DeltaError the listing-gap shapes above use.
            (
                "delta_log_emptied_by_concurrent_reset",
                deltalake.exceptions.TableNotFoundError("Generic delta kernel error: No files in log segment"),
                True,
            ),
            ("unrelated_delta_error", deltalake.exceptions.DeltaError("no protocol found in delta log"), False),
            ("wrong_exception_type", RuntimeError("No files in log segment"), False),
        ]
    )
    def test_classifies_parent_snapshot_log_race(self, _name: str, error: Exception, expected: bool):
        assert is_transient_parent_snapshot_log_race(error) is expected


class TestIsTransientMaintenanceError:
    @parameterized.expand(
        [
            # A DNS/pooler blip hit while resolving `job.folder_path()` on a pooled app-DB
            # connection (e.g. inside `_get_delta_table_uri`) isn't a maintenance bug.
            ("dns_resolution_failure", OperationalError("[Errno -2] Name or service not known"), True),
            ("pooler_dropped_connection", InterfaceError("connection already closed"), True),
            # The object-store and concurrent-maintenance classifiers must stay folded in — vacuum()
            # and optimize.compact() surface both shapes through this single maintenance check.
            (
                "object_store_blip",
                OSError("Generic S3 error: Error getting list response body: operation timed out"),
                True,
            ),
            (
                "concurrent_maintenance_race",
                deltalake.exceptions.DeltaError("Optimize selected-file scan failed while scanning data"),
                True,
            ),
            # A commit-conflict retry budget exhausted by sustained contention from another
            # concurrent maintenance pass — see TestIsTransientDeltaMaintenanceError above.
            (
                "commit_conflict_retries_exhausted",
                deltalake.exceptions.CommitFailedError(
                    "Commit failed: a concurrent transaction deleted data this operation read."
                ),
                True,
            ),
            # A full_refresh `reset_table` purging `_delta_log` out from under a concurrent
            # vacuum. The maintenance call sites only consult this folded-in classifier, so the
            # signature has to reach them through here too.
            (
                "missing_delta_log_commit_file",
                deltalake.exceptions.DeltaError(
                    "Generic error: Kernel error: File not found: "
                    "dlt/team_1_source_2/table/_delta_log/00000000000000000001.json"
                ),
                True,
            ),
            ("genuine_bug", RuntimeError("maintenance blew up"), False),
            # The watermark-persist connect (`update_sync_type_config_keys`) raises a bare OSError,
            # not an OperationalError, when this worker's own fd table is full — same condition
            # `postgres.py::_is_too_many_open_files_error` already retries on the source's connect path.
            ("watermark_persist_emfile", OSError(errno.EMFILE, "Too many open files"), True),
            ("watermark_persist_enfile", OSError(errno.ENFILE, "Too many open files in system"), True),
            # An OSError with an unrelated errno (e.g. a real permissions problem) must not be swept
            # up by the fd-exhaustion check just because it shares the exception type.
            ("unrelated_os_error_wrong_errno", OSError(errno.EACCES, "Permission denied"), False),
            # A primary failover briefly turns the write connection into a read-only standby mid
            # watermark-persist — Postgres raises ReadOnlySqlTransaction (25006), which psycopg
            # classifies under InternalError rather than OperationalError.
            (
                "watermark_persist_during_failover",
                _internal_error_with_cause(
                    psycopg.errors.ReadOnlySqlTransaction("cannot execute SELECT FOR UPDATE in a read-only transaction")
                ),
                True,
            ),
            (
                # `ensure_bucket_exists` already retries this exact shape (a bodyless HeadBucket 403,
                # same ambiguity as the HeadObject case in TestIsTransientObjectStoreError) before
                # giving up — an exhausted retry is the tail of that same local/self-hosted
                # object-store bootstrap race. Only safe to fold in here: this function backs the
                # best-effort pre-extraction probe, which has no retry budget to bypass.
                "exhausted_head_bucket_forbidden",
                botocore.exceptions.ClientError({"Error": {"Code": "403"}}, "HeadBucket"),
                True,
            ),
            (
                # A 403 from some other S3 operation isn't the bodyless-response ambiguity HeadBucket
                # has — must not be swept up just because it shares the error code.
                "other_operation_403_not_matched",
                botocore.exceptions.ClientError({"Error": {"Code": "403"}}, "PutObject"),
                False,
            ),
            (
                # A HeadBucket failure with a different code (e.g. a real AccessDenied that does
                # carry a body) isn't the bootstrap race either.
                "head_bucket_non_403_not_matched",
                botocore.exceptions.ClientError({"Error": {"Code": "AccessDenied"}}, "HeadBucket"),
                False,
            ),
            # Other InternalError subtypes (e.g. real corruption) must not be swept up by the
            # ReadOnlySqlTransaction check just because they share the same Django exception class.
            (
                "internal_error_unrelated_cause_not_matched",
                _internal_error_with_cause(psycopg.errors.DataCorrupted("index is corrupted")),
                False,
            ),
        ]
    )
    def test_classifies_transient_errors(self, _name: str, error: Exception, expected: bool):
        assert is_transient_maintenance_error(error) is expected


class TestIsInvalidVersionRace:
    @parameterized.expand(
        [
            # Two writers racing to commit the very first version of a brand-new table: the loser's
            # conflict check can't read back the winner's just-committed version 0 log entry.
            ("invalid_table_version_zero", deltalake.exceptions.DeltaError("Invalid table version: 0"), True),
            # The same race losing at a later version, not just table creation.
            ("invalid_table_version_nonzero", deltalake.exceptions.DeltaError("Invalid table version: 7"), True),
            # A distinct delta-rs error variant (`VersionDowngrade`, not `InvalidVersion`) with its own
            # message shape and a real bug to surface (a caller requesting an older version than
            # loaded) — must not be swept up by this race classifier.
            (
                "downgrade_error_not_matched",
                deltalake.exceptions.DeltaError("Cannot downgrade from version 5 to 2; use DeltaTable.load_version()"),
                False,
            ),
            ("unrelated_delta_error", deltalake.exceptions.DeltaError("no protocol found in delta log"), False),
            # `CommitFailedError` is a `DeltaError` subclass, but this classifier is deliberately exact-type
            # only — that variant already has its own dedicated handling via `CommitFailedError`.
            (
                "commit_failed_error_not_matched",
                deltalake.exceptions.CommitFailedError("Invalid table version: 0"),
                False,
            ),
            ("wrong_exception_type", RuntimeError("Invalid table version: 0"), False),
        ]
    )
    def test_classifies_invalid_version_race(self, _name: str, error: Exception, expected: bool):
        assert is_invalid_version_race(error) is expected


class TestIsMissingScanFileRace:
    @parameterized.expand(
        [
            (
                "data_file_404_during_scan",
                deltalake.exceptions.DeltaError(
                    "Generic DeltaTable error: Parquet error: Parquet error: Failed to fetch metadata "
                    "for file dlt/team_1_source_1/orders/part-00000-abc.snappy.parquet: Object Store "
                    "error: Object at location dlt/team_1_source_1/orders/part-00000-abc.snappy.parquet "
                    "not found: Error performing GET in 20ms - Server returned non-2xx status code: "
                    "404 Not Found"
                ),
                True,
            ),
            # Same needle, but the object store refused the read rather than reporting it missing —
            # a real, non-racy refusal that must stay out of this classifier.
            (
                "metadata_fetch_permission_denied_not_matched",
                deltalake.exceptions.DeltaError(
                    "Generic DeltaTable error: Parquet error: Failed to fetch metadata for file "
                    "dlt/team_1_source_1/orders/part-00000-abc.snappy.parquet: Object Store error: "
                    "The operation lacked the necessary privileges to complete"
                ),
                False,
            ),
            ("unrelated_delta_error", deltalake.exceptions.DeltaError("no protocol found in delta log"), False),
            # `CommitFailedError` is a `DeltaError` subclass, but this classifier is deliberately exact-type
            # only, mirroring `is_invalid_version_race` — a missing-file 404 during a commit itself isn't
            # this scan-planning race.
            (
                "commit_failed_error_not_matched",
                deltalake.exceptions.CommitFailedError("Failed to fetch metadata for file ... not found"),
                False,
            ),
            (
                "wrong_exception_type",
                RuntimeError("Failed to fetch metadata for file ... not found"),
                False,
            ),
        ]
    )
    def test_classifies_missing_scan_file_race(self, _name: str, error: Exception, expected: bool):
        assert is_missing_scan_file_race(error) is expected


class TestIsOffsetOverflowCompactionError:
    @parameterized.expand(
        [
            # delta-rs's Rust task panicking mid-compaction, surfaced as a generic DeltaError
            # rather than a typed one — see errors.py for why binning already-safe files together
            # can still overflow a 32-bit string/binary column offset.
            (
                "byte_array_offset_overflow_panic",
                deltalake.exceptions.DeltaError(
                    'Generic error: task 1237385 panicked with message "byte array offset overflow"'
                ),
                True,
            ),
            ("unrelated_delta_error", deltalake.exceptions.DeltaError("no protocol found in delta log"), False),
            # Same message shape but not the DeltaError type delta-rs actually raises for it.
            ("wrong_exception_type", RuntimeError('panicked with message "byte array offset overflow"'), False),
        ]
    )
    def test_classifies_offset_overflow_errors(self, _name: str, error: Exception, expected: bool):
        assert is_offset_overflow_compaction_error(error) is expected
