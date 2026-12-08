from django.test import override_settings

from parameterized import parameterized

from products.data_modeling.backend.temporal.activities.utils import strip_hostname_from_error


class TestStripHostnameFromError:
    @parameterized.expand(
        [
            # Pattern: "(from host:port)"
            (
                "Code: 159. DB::Exception (from chi-posthog-01.svc.cluster.local:9000): Timeout exceeded",
                "Code: 159. DB::Exception (from [host]): Timeout exceeded",
            ),
            # Pattern: "Received from host:port"
            (
                "Code: 159. DB::Exception: Received from chi-posthog-01.svc.cluster.local:9000. DB::Exception: Timeout exceeded",
                "Code: 159. DB::Exception: Received from [host]. DB::Exception: Timeout exceeded",
            ),
            # Pattern: IP address with port
            (
                "Code: 159. DB::Exception (from 10.0.0.1:9000): Memory limit exceeded",
                "Code: 159. DB::Exception (from [host]): Memory limit exceeded",
            ),
            # Pattern: IP with "Received from"
            (
                "DB::Exception: Received from 192.168.1.100:9000. Query exceeded memory limits",
                "DB::Exception: Received from [host]. Query exceeded memory limits",
            ),
            # Multiple hostnames in one message
            (
                "Error (from chi-01.local:9000): Received from chi-02.local:9440. Failed",
                "Error (from [host]): Received from [host]. Failed",
            ),
            # No hostname - should return unchanged
            (
                "Query failed to materialize: Type coercion error",
                "Query failed to materialize: Type coercion error",
            ),
            # Empty string
            (
                "",
                "",
            ),
            # Hostname in complex ClickHouse error
            (
                "Code: 241. DB::Exception: Memory limit (for query) exceeded: would use 5.00 GiB (from chi-posthog-production-01.clickhouse.svc.cluster.local:9000)",
                "Code: 241. DB::Exception: Memory limit (for query) exceeded: would use 5.00 GiB (from [host])",
            ),
            # IPv6 addresses with port (edge case)
            (
                "DB::Exception (from [::1]:9000): Some error",
                "DB::Exception (from [host]): Some error",
            ),
            # Hostname with subdomain
            (
                "Error (from chi.db.us-east-1.internal.company.com:9000): Query timeout",
                "Error (from [host]): Query timeout",
            ),
            # Non-standard port
            (
                "Received from chi-server.local:8443 - SSL error",
                "Received from [host] - SSL error",
            ),
            (
                "Code: 499. DB::Exception: Failed to read s3('https://warehouse-bucket.s3.amazonaws.com/dlt/team_1_model_abc/modeling/my_view/*.parquet', 'Parquet'): Access Denied",
                "Code: 499. DB::Exception: Failed to read s3('[internal storage]', 'Parquet'): Access Denied",
            ),
            (
                "Cannot open https://warehouse-bucket.s3.us-east-1.amazonaws.com/team_1/part-0.parquet (from chi-01.local:9000)",
                "Cannot open [internal storage] (from [host])",
            ),
            (
                "Cannot open https://s3.us-east-1.amazonaws.com/warehouse-bucket/team_1/part-0.parquet: timeout",
                "Cannot open [internal storage]: timeout",
            ),
            (
                'deltaLake("s3://warehouse-bucket/team_1_model_abc/modeling/my_view") failed',
                'deltaLake("[internal storage]") failed',
            ),
            (
                "Cannot open https://storage.example.com/dlt/team_1/part-0.parquet",
                "Cannot open [internal storage]",
            ),
            (
                "Access Denied: s3('https://customer-bucket.s3.amazonaws.com/exports/*.parquet') and s3://warehouse-bucket-copy/exports/a.parquet",
                "Access Denied: s3('https://customer-bucket.s3.amazonaws.com/exports/*.parquet') and s3://warehouse-bucket-copy/exports/a.parquet",
            ),
        ]
    )
    def test_strip_hostname_patterns(self, input_error: str, expected_output: str) -> None:
        with override_settings(
            BUCKET_URL="s3://warehouse-bucket",
            DATAWAREHOUSE_BUCKET="warehouse-bucket",
            DATAWAREHOUSE_BUCKET_DOMAIN="storage.example.com",
        ):
            result = strip_hostname_from_error(input_error)
        assert result == expected_output

    def test_malformed_bucket_url_setting_does_not_raise(self) -> None:
        with override_settings(BUCKET_URL="s3://[bad", DATAWAREHOUSE_BUCKET="warehouse-bucket"):
            result = strip_hostname_from_error("Cannot open s3://warehouse-bucket/a.parquet (from chi-01.local:9000)")
        assert result == "Cannot open [internal storage] (from [host])"
