from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.warehouse_sources.backend.connector_gateway.classification import (
    REFRESH_SCHEMAS_MESSAGE_CODES,
    classify_validate,
    make_classifier,
    make_discovery_classifier,
    make_list_accounts_classifier,
    make_preview_classifier,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    AccountKind,
    ConnectorAction,
    SourceError,
    SourceErrorCode,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccountListingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    HostNotAllowedError,
    TemporaryHostResolutionError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.setup_error_messages import (
    INVALID_CREDENTIALS_FALLBACK_MESSAGE,
    REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES,
    REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE,
    UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE,
    source_unavailable_message,
)

SOURCE_TYPE = "Postgres"
SECRET = "hunter2-secret-value"


class FakeSource:
    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "the api key was revoked": "The API key was revoked. Create a new one.",
            "quota exceeded": None,
        }


def _classify(classifier: Any, error: Exception) -> SourceError:
    classified = classifier(error, FakeSource())
    assert classified is not None
    return classified


def _shape(error: SourceError) -> tuple[SourceErrorCode, str, int, bool, bool]:
    return error.code, error.user_message, error.http_status, error.retryable, error.expected


class TestDiscoveryClassification(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "timeout",
                OSError("connection timed out"),
                SourceErrorCode.CONNECTION_TIMEOUT,
                "Connection timed out while fetching schemas from the source.",
                True,
            ),
            (
                "cannot_connect",
                OSError("could not connect to server: Connection refused"),
                SourceErrorCode.CONNECTION_FAILED,
                "Could not connect to the source. Check the host, port, and network access.",
                True,
            ),
            (
                "host_does_not_resolve",
                OSError('could not translate host name "db.example.com" to address'),
                SourceErrorCode.HOST_RESOLUTION_FAILED,
                "Could not resolve the source host.",
                False,
            ),
            (
                "network_unreachable",
                OSError("Network is unreachable"),
                SourceErrorCode.HOST_UNREACHABLE,
                "Could not reach the source network.",
                True,
            ),
            (
                "no_route",
                OSError("No route to host"),
                SourceErrorCode.HOST_UNREACHABLE,
                "Could not reach the source host.",
                True,
            ),
            (
                "bad_password",
                RuntimeError("FATAL: password authentication failed for user x"),
                SourceErrorCode.INVALID_CREDENTIALS,
                "Could not authenticate with the source. Check the connection credentials.",
                False,
            ),
            (
                "forbidden",
                RuntimeError("403 Forbidden"),
                SourceErrorCode.PERMISSION_DENIED,
                "The source credentials do not have permission to fetch schemas.",
                False,
            ),
            (
                "ssl_required",
                RuntimeError("SSL/TLS connection is required"),
                SourceErrorCode.SSL_REQUIRED,
                "SSL/TLS is required to connect to the source.",
                False,
            ),
            (
                "ssh_gateway",
                RuntimeError("Could not establish session to SSH gateway"),
                SourceErrorCode.SSH_TUNNEL_FAILED,
                "Could not establish an SSH tunnel to the source.",
                True,
            ),
            (
                "host_not_allowed",
                HostNotAllowedError("Database host not allowed: resolves to a private address"),
                SourceErrorCode.HOST_NOT_ALLOWED,
                DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
                False,
            ),
            (
                "temporary_resolution",
                TemporaryHostResolutionError("db.example.com"),
                SourceErrorCode.TEMPORARY_HOST_RESOLUTION,
                "Could not resolve the source host right now. Try again in a moment.",
                True,
            ),
        ]
    )
    def test_a_known_failure_gets_its_code_message_status_and_retry_flag(
        self, _name: str, error: Exception, code: SourceErrorCode, message: str, retryable: bool
    ) -> None:
        classified = _classify(make_discovery_classifier(SOURCE_TYPE), error)

        assert _shape(classified) == (code, message, 400, retryable, True)

    def test_a_source_without_schema_discovery_is_unavailable(self) -> None:
        classified = _classify(make_discovery_classifier(SOURCE_TYPE), NotImplementedError())

        assert _shape(classified) == (
            SourceErrorCode.SOURCE_UNAVAILABLE,
            source_unavailable_message(SOURCE_TYPE),
            400,
            False,
            True,
        )

    def test_a_message_that_the_source_maps_is_shown_as_it_is(self) -> None:
        classified = _classify(make_discovery_classifier(SOURCE_TYPE), RuntimeError("The API key was revoked."))

        assert _shape(classified) == (
            SourceErrorCode.SCHEMA_DISCOVERY_FAILED,
            "The API key was revoked. Create a new one.",
            400,
            False,
            True,
        )

    def test_a_message_of_the_source_map_keeps_the_code_that_the_error_text_names(self) -> None:
        class MapsPasswords(FakeSource):
            def get_non_retryable_errors(self) -> dict[str, str | None]:
                return {"password authentication failed": "The user or the password is wrong."}

        classified = make_discovery_classifier(SOURCE_TYPE)(
            RuntimeError("password authentication failed"), MapsPasswords()
        )

        assert classified is not None
        assert _shape(classified) == (
            SourceErrorCode.INVALID_CREDENTIALS,
            "The user or the password is wrong.",
            400,
            False,
            True,
        )

    def test_a_source_error_without_a_message_gets_the_fallback_and_stays_expected(self) -> None:
        classified = _classify(make_discovery_classifier(SOURCE_TYPE), RuntimeError("Quota exceeded for project"))

        assert _shape(classified) == (
            SourceErrorCode.SCHEMA_DISCOVERY_FAILED,
            REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE,
            400,
            False,
            True,
        )

    def test_an_error_that_nothing_names_gets_the_fallback_and_is_reported(self) -> None:
        classified = _classify(make_discovery_classifier(SOURCE_TYPE), RuntimeError("segfault in the driver"))

        assert _shape(classified) == (
            SourceErrorCode.SCHEMA_DISCOVERY_FAILED,
            REFRESH_SCHEMAS_FALLBACK_ERROR_MESSAGE,
            400,
            True,
            False,
        )

    def test_every_message_that_the_web_views_can_show_has_a_code(self) -> None:
        assert set(REFRESH_SCHEMAS_EXPECTED_ERROR_MESSAGES.values()) == set(REFRESH_SCHEMAS_MESSAGE_CODES)

    def test_the_raw_text_stays_in_the_detail(self) -> None:
        classified = _classify(
            make_discovery_classifier(SOURCE_TYPE), RuntimeError(f"password authentication failed, password={SECRET}")
        )

        assert SECRET not in classified.user_message
        assert SECRET in classified.detail
        assert classified.exception_type == "builtins.RuntimeError"


class TestValidateClassification(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "unsupported_character",
                UnicodeEncodeError("latin-1", "key’", 3, 4, "ordinal not in range"),
                SourceErrorCode.UNSUPPORTED_CREDENTIAL_CHARACTER,
                UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE,
            ),
            (
                "any_other_exception",
                RuntimeError("boom"),
                SourceErrorCode.INVALID_CREDENTIALS,
                INVALID_CREDENTIALS_FALLBACK_MESSAGE,
            ),
            (
                "even_a_known_host_failure",
                HostNotAllowedError("Database host not allowed: private"),
                SourceErrorCode.INVALID_CREDENTIALS,
                INVALID_CREDENTIALS_FALLBACK_MESSAGE,
            ),
        ]
    )
    def test_an_exception_fails_the_check_with_the_fixed_message(
        self, _name: str, error: Exception, code: SourceErrorCode, message: str
    ) -> None:
        classified = classify_validate(error, FakeSource())

        assert _shape(classified) == (code, message, 400, False, False)


class TestAccountAndPreviewClassification(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "oauth_not_supported",
                AccountKind.OAUTH,
                NotImplementedError(),
                SourceErrorCode.NOT_SUPPORTED,
                f"Source type {SOURCE_TYPE} does not support listing OAuth accounts",
            ),
            (
                "credential_not_supported",
                AccountKind.CREDENTIAL,
                NotImplementedError(),
                SourceErrorCode.NOT_SUPPORTED,
                f"Source type {SOURCE_TYPE} does not support listing accounts from credentials",
            ),
            (
                "revoked_token",
                AccountKind.OAUTH,
                IntegrationAccountListingError("The connection was revoked. Reconnect it."),
                SourceErrorCode.ACCOUNT_LISTING_FAILED,
                "The connection was revoked. Reconnect it.",
            ),
            (
                "rejected_key",
                AccountKind.CREDENTIAL,
                IntegrationAccountListingError("The provider rejected the key."),
                SourceErrorCode.ACCOUNT_LISTING_FAILED,
                "The provider rejected the key.",
            ),
        ]
    )
    def test_the_failures_that_the_account_pickers_answer_with_a_400(
        self, _name: str, kind: AccountKind, error: Exception, code: SourceErrorCode, message: str
    ) -> None:
        classified = _classify(make_list_accounts_classifier(kind, SOURCE_TYPE), error)

        assert _shape(classified) == (code, message, 400, False, True)

    @parameterized.expand([("oauth", AccountKind.OAUTH), ("credential", AccountKind.CREDENTIAL)])
    def test_a_bug_in_the_account_listing_is_not_classified(self, _name: str, kind: AccountKind) -> None:
        assert make_list_accounts_classifier(kind, SOURCE_TYPE)(ValueError("internal bug"), FakeSource()) is None

    @parameterized.expand(
        [
            (
                "manifest_error",
                ValueError("Manifest has no resources"),
                SourceErrorCode.INVALID_INPUT,
                "Manifest has no resources",
            ),
            (
                "not_a_custom_source",
                NotImplementedError(),
                SourceErrorCode.NOT_SUPPORTED,
                f"Preview is not supported for source type '{SOURCE_TYPE}'.",
            ),
        ]
    )
    def test_the_preview_failures_that_the_view_answers_with_a_400(
        self, _name: str, error: Exception, code: SourceErrorCode, message: str
    ) -> None:
        classified = _classify(make_preview_classifier(SOURCE_TYPE), error)

        assert _shape(classified) == (code, message, 400, False, True)

    def test_a_bug_in_the_preview_is_not_classified(self) -> None:
        assert make_preview_classifier(SOURCE_TYPE)(RuntimeError("internal bug"), FakeSource()) is None


class TestClassifierPerAction(SimpleTestCase):
    @parameterized.expand([(action.value, action) for action in ConnectorAction if action.value.startswith("source.")])
    def test_every_source_action_has_a_classifier(self, _name: str, action: ConnectorAction) -> None:
        assert make_classifier(action, source_type=SOURCE_TYPE, kind=AccountKind.OAUTH) is not None
