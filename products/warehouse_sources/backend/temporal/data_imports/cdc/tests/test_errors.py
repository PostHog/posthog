import psycopg.errors
from parameterized import parameterized

from posthog.psycopg_helpers import BINARY_RESULT_ERROR, BinaryResultRefusedError

from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import (
    MAX_FRIENDLY_MESSAGE_LENGTH,
    CDCErrorCategory,
    CDCErrorInfo,
    CDCMaskedKeyError,
    CDCMaskingKeyError,
    CDCSlotNotConfiguredError,
    CDCTransactionTooLargeError,
    cdc_error_info,
    classify_cdc_error,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import PostgresCDCAdapter


class _StubAdapter:
    """Minimal adapter that classifies only exceptions whose message contains a marker."""

    def __init__(self, marker: str, category: CDCErrorCategory) -> None:
        self._marker = marker
        self._category = category
        self.seen: list[BaseException] = []

    def classify_error(self, exc: BaseException) -> CDCErrorInfo | None:
        self.seen.append(exc)
        return cdc_error_info(self._category) if self._marker in str(exc) else None


class TestCDCErrorInfo:
    @parameterized.expand(
        [
            (CDCErrorCategory.AUTH_FAILED, False),
            (CDCErrorCategory.SSL_REQUIRED, False),
            (CDCErrorCategory.CERTIFICATE_REJECTED, False),
            (CDCErrorCategory.CONNECTION_FAILED, True),
            (CDCErrorCategory.HOST_UNREACHABLE, False),
            (CDCErrorCategory.QUOTA_EXCEEDED, False),
            (CDCErrorCategory.POOLER_TENANT_NOT_FOUND, False),
            (CDCErrorCategory.SLOT_MISSING, False),
            (CDCErrorCategory.SLOT_NOT_CONFIGURED, False),
            (CDCErrorCategory.PUBLICATION_MISSING, False),
            (CDCErrorCategory.SLOT_IN_USE, True),
            (CDCErrorCategory.WAL_DECODE_ERROR, False),
            (CDCErrorCategory.TRANSACTION_TOO_LARGE, False),
            (CDCErrorCategory.MASKED_KEY_CONFLICT, False),
            (CDCErrorCategory.UNKNOWN, True),
        ]
    )
    def test_retryable_flag(self, category, expected_retryable):
        info = cdc_error_info(category)
        assert info.category is category
        assert info.retryable is expected_retryable

    def test_every_category_has_a_capped_non_empty_message(self):
        for category in CDCErrorCategory:
            info = cdc_error_info(category)
            assert info.friendly_message
            assert len(info.friendly_message) <= MAX_FRIENDLY_MESSAGE_LENGTH


class TestClassifyCDCError:
    def test_delegates_to_adapter(self):
        adapter = _StubAdapter("boom", CDCErrorCategory.AUTH_FAILED)
        info = classify_cdc_error(RuntimeError("boom"), adapter)  # type: ignore[arg-type]
        assert info.category is CDCErrorCategory.AUTH_FAILED
        assert info.retryable is False

    def test_unknown_when_adapter_returns_none(self):
        adapter = _StubAdapter("never", CDCErrorCategory.AUTH_FAILED)
        info = classify_cdc_error(RuntimeError("something else"), adapter)  # type: ignore[arg-type]
        assert info.category is CDCErrorCategory.UNKNOWN
        assert info.retryable is True

    def test_unknown_when_adapter_missing(self):
        info = classify_cdc_error(RuntimeError("anything"), None)
        assert info.category is CDCErrorCategory.UNKNOWN

    def test_walks_cause_chain(self):
        # The classifiable error is the cause; the outer wrapper is opaque.
        cause = psycopg.errors.InvalidPassword("password authentication failed")
        wrapper = RuntimeError("extraction failed")
        wrapper.__cause__ = cause
        info = classify_cdc_error(wrapper, PostgresCDCAdapter())
        assert info.category is CDCErrorCategory.AUTH_FAILED

    def test_a_refusal_outranks_the_cursor_cleanup_error_raised_after_it(self):
        cleanup_error = psycopg.OperationalError("server closed the connection unexpectedly")
        cleanup_error.__context__ = BinaryResultRefusedError(BINARY_RESULT_ERROR)
        info = classify_cdc_error(cleanup_error, PostgresCDCAdapter())
        assert info.category is CDCErrorCategory.WAL_DECODE_ERROR
        assert info.retryable is False

    @parameterized.expand(
        [
            (
                "transaction_too_large",
                CDCTransactionTooLargeError("500001 events"),
                CDCErrorCategory.TRANSACTION_TOO_LARGE,
            ),
            ("masked_key", CDCMaskedKeyError("public.orders", ["id"]), CDCErrorCategory.MASKED_KEY_CONFLICT),
            (
                "masking_key_unavailable",
                CDCMaskingKeyError("WAREHOUSE_COLUMN_MASKING_KEY must be set"),
                CDCErrorCategory.MASKING_KEY_UNAVAILABLE,
            ),
        ]
    )
    def test_config_errors_are_classified_without_adapter(self, _name, exc, category):
        info = classify_cdc_error(exc, None)
        assert info.category is category
        assert info.retryable is False

    def test_masked_key_error_names_the_table_and_columns(self):
        # Capture fails every table on the source, so the message must say which one to fix.
        info = classify_cdc_error(CDCMaskedKeyError("public.orders", ["id", "tenant_id"]), None)
        assert "public.orders" in info.friendly_message
        assert "id, tenant_id" in info.friendly_message

    def test_slot_not_configured_is_classified_without_adapter(self):
        # A CDC-enabled source with no slot name is a config dead end, not a psycopg failure, so it
        # must classify to a non-retryable category regardless of engine adapter.
        info = classify_cdc_error(CDCSlotNotConfiguredError(), None)
        assert info.category is CDCErrorCategory.SLOT_NOT_CONFIGURED
        assert info.retryable is False

    def test_non_psycopg_exception_with_slot_message_is_not_classified(self):
        # A non-psycopg exception whose message happens to contain slot/auth patterns must not be
        # misclassified as non-retryable — only psycopg exceptions carry these patterns meaningfully.
        exc = RuntimeError("replication slot my_slot does not exist")
        info = classify_cdc_error(exc, PostgresCDCAdapter())
        assert info.category is CDCErrorCategory.UNKNOWN
        assert info.retryable is True

    def test_friendly_message_never_echoes_raw_exception(self):
        # A connection error carrying secrets must classify to the static friendly copy,
        # never interpolate the raw message — no credential/host leakage into latest_error.
        exc = psycopg.OperationalError("connection failed: password=hunter2 host=secret.db.internal:5432")
        info = classify_cdc_error(exc, PostgresCDCAdapter())
        assert info.category is CDCErrorCategory.CONNECTION_FAILED
        assert "hunter2" not in info.friendly_message
        assert "secret.db.internal" not in info.friendly_message
