import re
import time
import typing
import datetime as dt
import importlib
import collections.abc
from types import SimpleNamespace

import pytest
import time_machine
from unittest import mock

from django.core.cache import cache
from django.db import OperationalError

import grpc
import pyarrow as pa
import requests
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v23.enums import types as ga_enums
from google.ads.googleads.v23.errors.types.authorization_error import AuthorizationErrorEnum
from google.ads.googleads.v23.errors.types.errors import ErrorCode, GoogleAdsError, GoogleAdsFailure
from google.ads.googleads.v23.errors.types.request_error import RequestErrorEnum
from google.ads.googleads.v23.resources.types.change_event import ChangeEvent
from google.api_core import exceptions as google_api_exceptions
from google.auth import exceptions as google_auth_exceptions

from products.warehouse_sources.sources.google_ads._config import GoogleAdsIsMccAccountConfig, GoogleAdsSourceConfig
from products.warehouse_sources.sources.google_ads.configs import GoogleAdsResumeConfig, clean_customer_id
from products.warehouse_sources.sources.google_ads.google_ads import (
    GOOGLE_ADS_CALL_TIMEOUT_SECONDS,
    GOOGLE_ADS_INCREMENTAL_WINDOW_DAYS,
    GoogleAdsCallDeadlineExceeded,
    GoogleAdsColumn,
    GoogleAdsSearchService,
    GoogleAdsTable,
    _get_integration,
    _is_deadline_exceeded_error,
    _is_permission_denied_error,
    _is_rejected_page_token_error,
    _is_stale_page_token_error,
    _is_transient_client_init_error,
    _is_transient_grpc_error,
    _load_client_with_transient_retry,
    _resolve_protobuf_message_type_url,
    _search_as_arrow_tables,
    _search_by_campaign,
    _search_fields_with_transient_retry,
    get_schemas,
    google_ads_source,
)
from products.warehouse_sources.sources.google_ads.schemas import RESOURCE_SCHEMAS
from products.warehouse_sources.sources.google_ads.source import GoogleAdsSource
from products.warehouse_sources.sources.sdk import (
    IncrementalFieldType,
    IntegrationAccount,
    IntegrationAccountListingError,
    IntegrationNotFound,
    UnknownResourceError,
)

_CUSTOMER_ID_ERROR = "valid Google Ads customer ID"
_MANAGER_ID_ERROR = "valid Google Ads manager customer ID"


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("version", ["v23", "v24", "v25"])
@pytest.mark.parametrize("as_int", [False, True])
def test_change_resource_proto_plus_serializes_to_json(repeated, version, as_int):
    enum_types = importlib.import_module(f"google.ads.googleads.{version}.enums.types")
    message_type = enum_types.GoogleAdsFieldDataTypeEnum.GoogleAdsFieldDataType.MESSAGE
    value = ChangeEvent.ChangedResource(campaign={"name": "Example campaign"})
    column = GoogleAdsColumn(
        qualified_name="change_event.new_resource",
        data_type=int(message_type) if as_int else message_type,
        is_repeatable=repeated,
        type_url="google.ads.googleads.v23.resources.ChangeEvent.ChangedResource",
    )
    result = column.resolve_value([value] if repeated else value)
    assert '"name": "Example campaign"' in (result[0] if repeated else result)
    assert column.to_arrow_field().type == (pa.list_(pa.string()) if repeated else pa.string())


@pytest.mark.parametrize("version", ["v23", "v24", "v25"])
def test_change_event_date_metadata_preserves_time_in_arrow(version):
    enum_types = importlib.import_module(f"google.ads.googleads.{version}.enums.types")
    column = GoogleAdsColumn(
        qualified_name="change_event.change_date_time",
        data_type=enum_types.GoogleAdsFieldDataTypeEnum.GoogleAdsFieldDataType.DATE,
        is_repeatable=False,
        type_url="",
    )
    value = column.resolve_value("2026-04-01 12:34:56.123456")
    arrow = pa.Table.from_pylist([{column.name: value}], schema=pa.schema([column.to_arrow_field()]))
    assert arrow.to_pylist() == [{column.name: dt.datetime(2026, 4, 1, 12, 34, 56, 123456)}]


class TestCleanCustomerId:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("123-456-7890", "1234567890"),
            ("1234567890", "1234567890"),
            ("  123-456-7890  ", "1234567890"),
            ("123 456 7890", "1234567890"),
            ("", ""),
            (None, None),
        ],
    )
    def test_strips_to_bare_digits(self, raw, expected):
        assert clean_customer_id(raw) == expected


class TestGoogleAdsValidateConfig:
    def setup_method(self):
        self.source = GoogleAdsSource()

    def _customer_id_errors(self, job_inputs: dict) -> list[str]:
        _, errors = self.source.validate_config(job_inputs)
        return [e for e in errors if _CUSTOMER_ID_ERROR in e]

    def _manager_id_errors(self, job_inputs: dict) -> list[str]:
        _, errors = self.source.validate_config(job_inputs)
        return [e for e in errors if _MANAGER_ID_ERROR in e]

    @pytest.mark.parametrize(
        "customer_id",
        ["123-456-7890", "1234567890", "123 456 7890", "  123-456-7890  "],
    )
    def test_accepts_any_common_customer_id_format(self, customer_id):
        assert self._customer_id_errors({"customer_id": customer_id}) == []

    @pytest.mark.parametrize(
        "customer_id",
        ["12345", "123-456-789", "abcd", "123-456-78901"],
    )
    def test_rejects_invalid_customer_id(self, customer_id):
        assert len(self._customer_id_errors({"customer_id": customer_id})) == 1

    @pytest.mark.parametrize(
        "mcc_client_id",
        ["123-456-7890", "1234567890", "123 456 7890", "  123-456-7890  "],
    )
    def test_accepts_any_common_manager_customer_id_format(self, mcc_client_id):
        job_inputs = {
            "customer_id": "1234567890",
            "is_mcc_account": {"enabled": True, "mcc_client_id": mcc_client_id},
        }
        assert self._manager_id_errors(job_inputs) == []

    def test_rejects_invalid_manager_customer_id(self):
        job_inputs = {
            "customer_id": "1234567890",
            "is_mcc_account": {"enabled": True, "mcc_client_id": "123"},
        }
        assert len(self._manager_id_errors(job_inputs)) == 1

    @pytest.mark.parametrize("is_mcc_account", [False, True, None])
    def test_non_dict_is_mcc_account_does_not_crash(self, is_mcc_account):
        # API callers may send is_mcc_account as a plain bool instead of the switch-group dict;
        # validate_config must not crash trying to read `.get("enabled")` off it.
        job_inputs = {"customer_id": "1234567890", "is_mcc_account": is_mcc_account}
        assert self._manager_id_errors(job_inputs) == []

    @pytest.mark.parametrize("is_mcc_account", [{"enabled": False}, False])
    def test_disabled_mcc_account_without_manager_id_is_valid(self, is_mcc_account):
        job_inputs = {
            "customer_id": "123-456-7890",
            "google_ads_integration_id": 1,
            "is_mcc_account": is_mcc_account,
        }
        assert self.source.validate_config(job_inputs) == (True, [])
        assert self.source.parse_config(job_inputs).is_mcc_account is None


class TestGoogleAdsNonRetryableErrors:
    def setup_method(self):
        self.source = GoogleAdsSource()
        self.non_retryable = self.source.get_non_retryable_errors()

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Real RefreshError string observed in production when the refresh
            # token has been revoked / expired — reported by `str(e)` on
            # google.auth.exceptions.RefreshError.
            "('invalid_grant: Bad Request', {'error': 'invalid_grant', 'error_description': 'Bad Request'})",
            "('invalid_grant: Token has been expired or revoked.', {'error': 'invalid_grant', 'error_description': 'Token has been expired or revoked.'})",
            "('invalid_grant: Invalid grant: account not found', {'error': 'invalid_grant', 'error_description': 'Invalid grant: account not found'})",
        ],
    )
    def test_invalid_grant_is_non_retryable(self, error_msg):
        assert any(pattern in error_msg for pattern in self.non_retryable), (
            f"RefreshError message {error_msg!r} did not match any non-retryable pattern"
        )

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Real RefreshError strings observed in production when a Google Workspace
            # admin has restricted third-party API access for the app. Reported by
            # `str(e)` on google.auth.exceptions.RefreshError.
            (
                "('access_not_configured: Access to your account data (which may include HIPAA and PHI data) is "
                "restricted by policies within your organization. Please contact the administrator of your "
                "organization for more information regarding API access from third-party applications.', "
                "{'error': 'access_not_configured', 'error_description': 'Access to your account data ...'})"
            ),
            (
                "('access_not_configured: You can't access this app until an admin at your institution reviews "
                "and configures access for it. If you need access to this app,', {'error': 'access_not_configured', "
                "'error_description': 'You can't access this app ...'})"
            ),
        ],
    )
    def test_access_not_configured_is_non_retryable(self, error_msg):
        assert any(pattern in error_msg for pattern in self.non_retryable), (
            f"RefreshError message {error_msg!r} did not match any non-retryable pattern"
        )

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Observed in production: requesting metrics against a manager (MCC) account.
            (
                "errors {\n  error_code {\n    query_error: REQUESTED_METRICS_FOR_MANAGER\n  }\n  "
                'message: "Metrics cannot be requested for a manager account. To retrieve metrics, '
                'issue separate requests against each client account under the manager account."\n}\n'
            ),
            # Other Google Ads specific failures that should stop retrying.
            "PERMISSION_DENIED: The caller does not have permission",
            "UNAUTHENTICATED: Request had invalid authentication credentials",
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT: Request had insufficient authentication scopes",
            "Customer: Account has been deleted",
            "INVALID_CUSTOMER_ID: Customer ID is not valid",
        ],
    )
    def test_permanent_auth_errors_are_non_retryable(self, error_msg):
        is_non_retryable = any(pattern in error_msg for pattern in self.non_retryable.keys())
        assert is_non_retryable, f"Expected error to be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # The ORM text for a deleted OAuth integration row.
            "Integration matching query does not exist.",
            # `_get_integration` raises `IntegrationNotFound` with this text for the same case.
            "Integration not found: 42",
        ],
    )
    def test_missing_integration_is_non_retryable(self, error_msg):
        is_non_retryable = any(pattern in error_msg for pattern in self.non_retryable.keys())
        assert is_non_retryable, f"Expected error to be non-retryable: {error_msg}"

    def test_missing_integration_has_friendly_message(self):
        friendly = self.non_retryable["Integration matching query does not exist"]
        assert friendly is not None
        assert "reconnect" in friendly.lower()

    @pytest.mark.parametrize(
        "error_msg",
        [
            # `str(google.api_core.exceptions.Unauthenticated)` as it propagates from
            # `GoogleAdsService.search` — gapic wraps the transport-level UNAUTHENTICATED as
            # "401 {message}", so it carries the human message but not the bare status token.
            (
                "401 Request is missing required authentication credential. Expected OAuth 2 access "
                "token, login cookie or other valid authentication credential. See "
                "https://developers.google.com/identity/sign-in/web/devconsole-project."
            ),
            # The other gapic-wrapped Unauthenticated message, seen on the sync path when the OAuth
            # access token is rejected — same "401 {message}" shape, no bare UNAUTHENTICATED token.
            (
                "401 Request had invalid authentication credentials. Expected OAuth 2 access "
                "token, login cookie or other valid authentication credential. See "
                "https://developers.google.com/identity/sign-in/web/devconsole-project."
            ),
        ],
    )
    def test_missing_auth_credential_is_non_retryable(self, error_msg):
        is_non_retryable = any(pattern in error_msg for pattern in self.non_retryable.keys())
        assert is_non_retryable, f"Expected error to be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "pattern",
        [
            "Request is missing required authentication credential",
            "Request had invalid authentication credentials",
        ],
    )
    def test_auth_credential_patterns_have_friendly_message(self, pattern):
        friendly = self.non_retryable[pattern]
        assert friendly is not None
        assert "reconnect" in friendly.lower()

    def test_other_model_does_not_exist_is_not_swallowed(self):
        # The pattern is model-specific so an unrelated model's DoesNotExist — which may be a real
        # bug — is not silently treated as non-retryable.
        error_msg = "ExternalDataSchema matching query does not exist."
        assert not any(pattern in error_msg for pattern in self.non_retryable.keys())

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Transient network/infrastructure errors should still be retried.
            "DeadlineExceeded: 504 Deadline Exceeded",
            "UNAVAILABLE: The service is currently unavailable",
            "ConnectionError: Connection reset by peer",
            "INTERNAL: Internal server error",
            # A RefreshError wrapping a transient 502 from Google's token endpoint shares the
            # same error-tracking group as access_not_configured but must remain retryable.
            "('<!DOCTYPE html><title>Error 502 (Server Error)!!1</title>', None)",
        ],
    )
    def test_transient_errors_are_retryable(self, error_msg):
        is_non_retryable = any(pattern in error_msg for pattern in self.non_retryable.keys())
        assert not is_non_retryable, f"Expected error to be retryable: {error_msg}"

    @pytest.mark.parametrize(
        "pattern",
        [
            "PERMISSION_DENIED",
            "UNAUTHENTICATED",
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
            "Account has been deleted",
            "INVALID_CUSTOMER_ID",
            "REQUESTED_METRICS_FOR_MANAGER",
            "invalid_grant",
            "access_not_configured",
            "Request is missing required authentication credential",
            "Request had invalid authentication credentials",
        ],
    )
    def test_documented_patterns_present(self, pattern):
        assert pattern in self.non_retryable

    def test_every_pattern_has_user_facing_copy(self):
        # A pattern mapped to None leaves the raw error on the job, which for this source is a gRPC
        # status and protobuf dump (peer IP included) that means nothing to the customer.
        assert [pattern for pattern, message in self.non_retryable.items() if message is None] == []

    @pytest.mark.parametrize(
        "specific_pattern",
        [
            # Google returns these under a PERMISSION_DENIED status, so the generic status pattern
            # would match them too. The finalization activity shows the first match, so the specific
            # pattern has to come first or the customer is told to fix the wrong thing.
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
            "Account has been deleted",
        ],
    )
    def test_specific_codes_are_matched_before_the_generic_status(self, specific_pattern):
        patterns = list(self.non_retryable.keys())
        assert patterns.index(specific_pattern) < patterns.index("PERMISSION_DENIED")

    def test_requested_metrics_for_manager_has_user_facing_message(self):
        message = self.non_retryable["REQUESTED_METRICS_FOR_MANAGER"]
        assert message is not None
        assert "manager" in message.lower()

    def test_invalid_grant_has_friendly_message(self):
        friendly = self.non_retryable["invalid_grant"]
        assert friendly is not None
        assert "reconnect" in friendly.lower()

    def test_access_not_configured_has_friendly_message(self):
        friendly = self.non_retryable["access_not_configured"]
        assert friendly is not None
        assert "admin" in friendly.lower()


class TestGoogleAdsRetryableErrors:
    def setup_method(self):
        self.source = GoogleAdsSource()
        self.retryable = self.source.get_retryable_errors()

    @pytest.mark.parametrize(
        "error_msg",
        [
            # str(google.api_core.exceptions.ResourceExhausted) as it propagates once
            # `_call_with_transient_retry`'s in-process retry budget (see google_ads.py) is
            # exhausted on a quota/rate-limit RESOURCE_EXHAUSTED.
            "Resource has been exhausted (e.g. check quota).",
            # str(GoogleAdsCallDeadlineExceeded) raised when a single call runs past
            # GOOGLE_ADS_CALL_TIMEOUT_SECONDS (see google_ads.py).
            f"Google Ads call did not finish within {GOOGLE_ADS_CALL_TIMEOUT_SECONDS} seconds",
        ],
    )
    def test_known_self_recovering_errors_are_retryable(self, error_msg):
        # If either pattern drops out of get_retryable_errors(), a condition Temporal's activity
        # retry already recovers from on its own starts polluting error tracking as noise.
        assert any(pattern in error_msg for pattern in self.retryable)

    def test_receive_limit_exhausted_is_not_retryable(self):
        # The client-side "Received message larger than max" abort is deterministic (see
        # `_is_transient_grpc_error`) — it must not be swallowed as benign noise here.
        error_msg = "Received message larger than max (90000000 vs. 67108864)"
        assert not any(pattern in error_msg for pattern in self.retryable)


class TestGoogleAdsLookbackDefault:
    _SCHEMAS_PATH = "products.warehouse_sources.sources.google_ads.google_ads.get_schemas"

    def test_incremental_stats_schemas_get_default_lookback_dimensions_do_not(self):
        from products.warehouse_sources.sources.google_ads.source import GOOGLE_ADS_STATS_INCREMENTAL_LOOKBACK_SECONDS

        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        # get_schemas() queries the Google Ads API for selectable fields; the static incremental-field
        # map (real, not mocked) is what marks a table incremental, so stub the network call with one
        # stats table (has a segments.date filter) and one dimension table (does not).
        fake_tables = {
            "campaign_stats": SimpleNamespace(description=None, should_sync_default=True),
            "campaign": SimpleNamespace(description=None, should_sync_default=True),
        }
        with mock.patch(self._SCHEMAS_PATH, return_value=fake_tables):
            schemas = {s.name: s for s in GoogleAdsSource().get_schemas(config, team_id=1)}

        assert schemas["campaign_stats"].supports_incremental is True
        assert (
            schemas["campaign_stats"].default_incremental_lookback_seconds
            == GOOGLE_ADS_STATS_INCREMENTAL_LOOKBACK_SECONDS
        )
        assert schemas["campaign"].supports_incremental is False
        assert schemas["campaign"].default_incremental_lookback_seconds is None
        # The default must satisfy the 60-day cap the creation/update endpoints enforce, or creation
        # would reject it. It must also stay under 30 days: that window re-read a trailing month of
        # the stats tables on every incremental run, multiplying both synced rows and warehouse spend.
        assert 0 < GOOGLE_ADS_STATS_INCREMENTAL_LOOKBACK_SECONDS < 2_592_000


class TestGrpcReceiveLimit:
    # The largest search page observed aborting syncs in production was ~103 MB; the gRPC
    # client must accept at least that much for the resource to sync at all.
    _SDK_DEFAULT = 64 * 1024 * 1024
    _LARGEST_OBSERVED_PAYLOAD = 103_046_535

    def test_raises_sdk_default_receive_limit(self):
        from google.ads.googleads import client as google_ads_client_module

        from products.warehouse_sources.sources.google_ads.google_ads import (
            GRPC_MAX_RECEIVE_MESSAGE_LENGTH,
            _ensure_grpc_receive_limit,
        )

        _ensure_grpc_receive_limit()

        options = dict(google_ads_client_module._GRPC_CHANNEL_OPTIONS)
        assert options["grpc.max_receive_message_length"] == GRPC_MAX_RECEIVE_MESSAGE_LENGTH
        assert GRPC_MAX_RECEIVE_MESSAGE_LENGTH > self._SDK_DEFAULT
        assert GRPC_MAX_RECEIVE_MESSAGE_LENGTH > self._LARGEST_OBSERVED_PAYLOAD

    def test_is_idempotent(self):
        from google.ads.googleads import client as google_ads_client_module

        from products.warehouse_sources.sources.google_ads.google_ads import _ensure_grpc_receive_limit

        _ensure_grpc_receive_limit()
        _ensure_grpc_receive_limit()

        keys = [key for key, _ in google_ads_client_module._GRPC_CHANNEL_OPTIONS]
        assert keys.count("grpc.max_receive_message_length") == 1


class TestValidateCredentials:
    @pytest.mark.parametrize("start_date", ["last tuesday", "2020", "01/02/2020", "9999999999"])
    def test_an_unreadable_start_date_is_rejected_at_setup(self, start_date: str) -> None:
        # The sync treats an unreadable value as unset, so without this the source would import a
        # range nobody asked for and nothing would say why. A partial date is the worse case: it
        # reads as a year but a lenient parser would resolve it against the day the sync ran.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1, start_date=start_date)

        ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        # Names the field as the form labels it, since this reaches the user as the body of a 400.
        assert message is not None and message.startswith("Start date")

    def test_a_readable_start_date_passes_validation_through(self) -> None:
        # Whitespace and a full timestamp are both readable, and neither should stop a connection.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1, start_date=" 2020-01-01 ")
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            side_effect=IntegrationNotFound(),
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        # Reaches the connection attempt rather than being turned away on the date.
        assert ok is False
        assert "no longer exists" in (message or "")

    def test_missing_integration_does_not_exist_returns_reconnect_message(self):
        # `google_ads_client` calls `Integration.objects.get(...)`, which raises the typed
        # `IntegrationNotFound` when the OAuth connection row is gone. Surface an
        # actionable reconnect message instead of the raw ORM error.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            side_effect=IntegrationNotFound(),
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        assert "no longer exists" in (message or "")
        assert "Integration matching query" not in (message or "")

    def test_missing_integration_string_match_returns_friendly_message(self):
        # The same condition can also surface as a generic exception whose message contains
        # the ORM "matching query does not exist" text; still surface a reconnect message.
        config = GoogleAdsSourceConfig(customer_id="123-456-7890", google_ads_integration_id=1)
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            side_effect=Exception("Integration matching query does not exist"),
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        assert "reconnect your Google Ads account" in (message or "")

    def test_permission_denied_returns_actionable_message(self):
        # A connected login that can't access the customer ID surfaces as a raw gRPC PERMISSION_DENIED
        # dump (with a per-request peer IP) at validate time. Surface a clean, actionable prompt rather
        # than leaking the protobuf dump to the wizard.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        client = mock.Mock()
        client.get_service.return_value.list_accessible_customers.side_effect = Exception(
            'status = StatusCode.PERMISSION_DENIED\n\tdetails = "The caller does not have permission"\n\t'
            'debug_error_string = "peer_address:ipv4:216.239.36.223:443"'
        )
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            return_value=client,
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        assert "reconnect your Google Ads account" in (message or "")
        assert "216.239.36.223" not in (message or "")
        assert "StatusCode" not in (message or "")

    def test_insufficient_scope_tells_the_user_to_reconnect(self):
        # Google raises this when the stored OAuth token was granted without the adwords scope.
        # A user cannot act on "the required scopes" because they never choose scopes, so the
        # wizard has to ask for the same reconnect the sync path asks for.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        client = mock.Mock()
        client.get_service.return_value.list_accessible_customers.side_effect = Exception(
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT: Request had insufficient authentication scopes"
        )
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            return_value=client,
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        assert "Reconnect your Google account" in (message or "")
        assert "allow Google Ads access when Google asks" in (message or "")
        assert "scopes" not in (message or "")

    def test_transient_google_side_error_returns_retry_message(self):
        # A transient INTERNAL/UNAVAILABLE blip from Google stringifies as a raw gRPC status plus a
        # protobuf failure dump. Surface a clean retry prompt instead of leaking that to the wizard.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        client = mock.Mock()
        client.get_service.return_value.list_accessible_customers.side_effect = (
            google_api_exceptions.InternalServerError("500 Internal error encountered.")
        )
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            return_value=client,
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        assert "try again" in (message or "")
        assert "Internal error encountered" not in (message or "")

    def test_invalid_argument_returns_actionable_message(self):
        # A malformed request surfaces as a raw gRPC INVALID_ARGUMENT dump (with a per-request peer IP)
        # at validate time. Surface a clean, actionable prompt rather than leaking the protobuf dump.
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        client = mock.Mock()
        client.get_service.return_value.list_accessible_customers.side_effect = Exception(
            'status = StatusCode.INVALID_ARGUMENT\n\tdetails = "Request contains an invalid argument."\n\t'
            'debug_error_string = "peer_address:ipv4:172.217.112.4:443"'
        )
        with mock.patch(
            "products.warehouse_sources.sources.google_ads.google_ads.google_ads_client",
            return_value=client,
        ):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is False
        assert "customer ID" in (message or "")
        assert "172.217.112.4" not in (message or "")
        assert "StatusCode" not in (message or "")


def _google_ads_exception(request_error: int) -> GoogleAdsException:
    failure = GoogleAdsFailure(
        errors=[
            GoogleAdsError(
                error_code=ErrorCode(request_error=request_error),
                message="Page token is invalid."
                if request_error == RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN
                else "boom",
            )
        ]
    )
    return GoogleAdsException(error=None, call=None, failure=failure, request_id="req-1")


def _google_ads_exception_with_trigger(request_error: int, trigger_value: str) -> GoogleAdsException:
    # A failure whose request_error code the pinned library can't decode (surfaced as UNKNOWN /
    # "The error code is not in this version.") but whose trigger still echoes the offending value.
    error = GoogleAdsError(
        error_code=ErrorCode(request_error=request_error),
        message="The error code is not in this version.",
    )
    error.trigger.string_value = trigger_value
    failure = GoogleAdsFailure(errors=[error])
    return GoogleAdsException(error=None, call=None, failure=failure, request_id="req-1")


def _string_column(qualified_name: str) -> GoogleAdsColumn:
    return GoogleAdsColumn(
        qualified_name=qualified_name,
        data_type=ga_enums.GoogleAdsFieldDataTypeEnum.GoogleAdsFieldDataType.STRING,
        is_repeatable=False,
        type_url="",
    )


def _pa_table_with_rows(num_rows: int) -> pa.Table:
    """A minimal Arrow table standing in for a window's extracted page; only its row count matters."""
    return pa.table({"campaign_id": [str(i) for i in range(num_rows)], "segments_date": ["2026-01-01"] * num_rows})


def _single_row_table() -> GoogleAdsTable:
    return GoogleAdsTable(
        name="campaign",
        alias="campaign",
        columns=[_string_column("campaign.name")],
        parents=None,
        requires_filter=False,
        primary_key=[],
        should_sync_default=True,
        description=None,
    )


def _stats_table() -> GoogleAdsTable:
    # A report table (requires_filter=True) whose only incremental field is ever segments.date.
    return GoogleAdsTable(
        name="campaign_stats",
        alias="campaign_stats",
        columns=[_string_column("campaign.id"), _string_column("segments.date")],
        parents=None,
        requires_filter=True,
        primary_key=["campaign.id", "segments.date"],
        should_sync_default=True,
        description=None,
    )


def _single_page() -> SimpleNamespace:
    return SimpleNamespace(
        field_mask=SimpleNamespace(paths=["campaign.name"]),
        results=[SimpleNamespace(campaign=SimpleNamespace(name="Acme"))],
        next_page_token="",
    )


class _FakeService:
    """Raises INVALID_PAGE_TOKEN for any non-empty token, succeeds on the first page."""

    def __init__(self, page: SimpleNamespace, error_on_token: GoogleAdsException | None = None):
        self.page = page
        self.error_on_token = error_on_token or _google_ads_exception(RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN)
        self.calls: list[str] = []

    def search(self, request: dict, timeout: float | None = None):
        self.calls.append(request["page_token"])
        if request["page_token"]:
            raise self.error_on_token
        return SimpleNamespace(pages=iter([self.page]))


class _FakeResumableManager:
    def __init__(self, saved_token: str | None):
        self._saved = saved_token
        self.saved_states: list[str] = []

    def can_resume(self) -> bool:
        return self._saved is not None

    def load_state(self) -> GoogleAdsResumeConfig | None:
        return GoogleAdsResumeConfig(page_token=self._saved) if self._saved is not None else None

    def save_state(self, data: GoogleAdsResumeConfig) -> None:
        self.saved_states.append(data.page_token)


class TestStalePageTokenDetection:
    @pytest.mark.parametrize(
        "exc, expected",
        [
            (_google_ads_exception(RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN), True),
            # Google returns a distinct EXPIRED_PAGE_TOKEN when a once-valid token aged out
            # between runs — the resumption recovery must treat it the same as INVALID_PAGE_TOKEN.
            (_google_ads_exception(RequestErrorEnum.RequestError.EXPIRED_PAGE_TOKEN), True),
            (_google_ads_exception(RequestErrorEnum.RequestError.RESOURCE_NAME_MISSING), False),
            # A non-``GoogleAdsException`` shape (no ``failure``) must not match.
            (SimpleNamespace(failure=None), False),
        ],
    )
    def test_is_stale_page_token_error(self, exc, expected):
        assert _is_stale_page_token_error(exc) is expected


class TestRejectedPageTokenDetection:
    @pytest.mark.parametrize(
        "exc, page_token, expected",
        [
            # Google rejected our token with a code the pinned library can't decode, but the
            # failure trigger echoes the exact token we sent — recognise it as a stale token.
            (
                _google_ads_exception_with_trigger(RequestErrorEnum.RequestError.UNKNOWN, "SAVED_TOKEN"),
                "SAVED_TOKEN",
                True,
            ),
            # A trigger naming some other value must not be mistaken for a rejected page token.
            (_google_ads_exception_with_trigger(RequestErrorEnum.RequestError.UNKNOWN, "other"), "SAVED_TOKEN", False),
            # An empty page token (first-page request) can never be the rejected value.
            (_google_ads_exception_with_trigger(RequestErrorEnum.RequestError.UNKNOWN, ""), "", False),
            # A non-``GoogleAdsException`` shape (no ``failure``) must not match.
            (SimpleNamespace(failure=None), "SAVED_TOKEN", False),
        ],
    )
    def test_is_rejected_page_token_error(self, exc, page_token, expected):
        assert _is_rejected_page_token_error(exc, page_token) is expected


class TestSearchPageTokenResumption:
    @pytest.mark.parametrize(
        "request_error",
        [
            RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN,
            RequestErrorEnum.RequestError.EXPIRED_PAGE_TOKEN,
        ],
    )
    def test_restarts_pagination_when_saved_page_token_stale(self, request_error):
        service = _FakeService(_single_page(), error_on_token=_google_ads_exception(request_error))
        manager = _FakeResumableManager(saved_token="STALE_TOKEN")

        tables = list(
            _search_as_arrow_tables(
                service=service,  # type: ignore[arg-type]
                customer_id="1234567890",
                query="SELECT campaign.name FROM campaign",
                table=_single_row_table(),
                resumable_source_manager=manager,  # type: ignore[arg-type]
            )
        )

        # The stale token was tried, rejected, then pagination restarted from the first page.
        assert service.calls == ["STALE_TOKEN", ""]
        # The stale token is cleared from saved state so a later resume won't reuse it.
        assert manager.saved_states == [""]
        # Rows are still yielded — the data was never lost.
        assert [t.to_pylist() for t in tables] == [[{"campaign_name": "Acme"}]]

    def test_restarts_pagination_when_page_token_rejected_with_unrecognised_code(self):
        # Google rejected the saved token with a request_error code the pinned library can't
        # decode (UNKNOWN / "The error code is not in this version."), so the code-text match
        # misses it; the trigger echoing the token is the only stable signal to restart.
        service = _FakeService(
            _single_page(),
            error_on_token=_google_ads_exception_with_trigger(RequestErrorEnum.RequestError.UNKNOWN, "STALE_TOKEN"),
        )
        manager = _FakeResumableManager(saved_token="STALE_TOKEN")

        tables = list(
            _search_as_arrow_tables(
                service=service,  # type: ignore[arg-type]
                customer_id="1234567890",
                query="SELECT campaign.name FROM campaign",
                table=_single_row_table(),
                resumable_source_manager=manager,  # type: ignore[arg-type]
            )
        )

        assert service.calls == ["STALE_TOKEN", ""]
        assert manager.saved_states == [""]
        assert [t.to_pylist() for t in tables] == [[{"campaign_name": "Acme"}]]

    def test_other_google_ads_errors_propagate(self):
        service = _FakeService(
            _single_page(),
            error_on_token=_google_ads_exception(RequestErrorEnum.RequestError.RESOURCE_NAME_MISSING),
        )
        manager = _FakeResumableManager(saved_token="STALE_TOKEN")

        with pytest.raises(GoogleAdsException):
            list(
                _search_as_arrow_tables(
                    service=service,  # type: ignore[arg-type]
                    customer_id="1234567890",
                    query="SELECT campaign.name FROM campaign",
                    table=_single_row_table(),
                    resumable_source_manager=manager,  # type: ignore[arg-type]
                )
            )

        # No restart attempt — the token was never reset.
        assert manager.saved_states == []

    def test_invalid_page_token_without_saved_state_does_not_loop(self):
        # Guards against an infinite restart loop: with no resumable token, an
        # INVALID_PAGE_TOKEN on the first (empty-token) request must propagate.
        always_failing = SimpleNamespace(
            calls=[],
        )

        def _always_raise(request: dict, timeout: float | None = None):
            always_failing.calls.append(request["page_token"])
            raise _google_ads_exception(RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN)

        always_failing.search = _always_raise
        manager = _FakeResumableManager(saved_token=None)

        with pytest.raises(GoogleAdsException):
            list(
                _search_as_arrow_tables(
                    service=always_failing,  # type: ignore[arg-type]
                    customer_id="1234567890",
                    query="SELECT campaign.name FROM campaign",
                    table=_single_row_table(),
                    resumable_source_manager=manager,  # type: ignore[arg-type]
                )
            )

        assert always_failing.calls == [""]
        assert manager.saved_states == []


_CLIENT_PATH = "products.warehouse_sources.sources.google_ads.google_ads.GoogleAdsClient"
_SLEEP_PATH = "products.warehouse_sources.sources.google_ads.google_ads.time.sleep"

# The HTML body Google's frontend returns for a transient 502 on the OAuth token endpoint, as it
# reaches `str()` on the resulting RefreshError. google-auth does not flag this status retryable.
_BAD_GATEWAY_TOKEN_ENDPOINT_BODY = (
    "<!DOCTYPE html>\n<html lang=en>\n  <title>Error 502 (Server Error)!!1</title>\n"
    "  <p>The server encountered a temporary error and could not complete your request."
)


class TestLoadClientTransientRetry:
    def test_retries_transport_error_then_succeeds(self):
        client = object()
        load = mock.Mock(
            side_effect=[
                google_auth_exceptions.TransportError("timed out"),
                google_auth_exceptions.TransportError("timed out"),
                client,
            ]
        )

        with mock.patch(_CLIENT_PATH) as ga_client, mock.patch(_SLEEP_PATH) as sleep:
            ga_client.load_from_dict = load
            result = _load_client_with_transient_retry({"refresh_token": "x"})

        assert result is client
        assert load.call_count == 3
        # Backoff grows per attempt per `min(2 * attempt, 30)`: 2s after the 1st failure, 4s after the 2nd.
        assert sleep.call_args_list == [mock.call(2), mock.call(4)]

    def test_retries_transient_refresh_error_then_succeeds(self):
        # A 502 from Google's token endpoint surfaces as a RefreshError (not TransportError) and
        # google-auth does not flag it retryable, but it's a transient server-side blip — ride it
        # out in-process rather than failing the whole import activity before a row is fetched.
        client = object()
        load = mock.Mock(
            side_effect=[
                google_auth_exceptions.RefreshError(_BAD_GATEWAY_TOKEN_ENDPOINT_BODY),
                client,
            ]
        )

        with mock.patch(_CLIENT_PATH) as ga_client, mock.patch(_SLEEP_PATH) as sleep:
            ga_client.load_from_dict = load
            result = _load_client_with_transient_retry({"refresh_token": "x"})

        assert result is client
        assert load.call_count == 2
        assert sleep.call_args_list == [mock.call(2)]

    def test_reraises_after_exhausting_attempts(self):
        load = mock.Mock(side_effect=google_auth_exceptions.TransportError("timed out"))

        with mock.patch(_CLIENT_PATH) as ga_client, mock.patch(_SLEEP_PATH) as sleep:
            ga_client.load_from_dict = load
            with pytest.raises(google_auth_exceptions.TransportError):
                _load_client_with_transient_retry({"refresh_token": "x"}, max_attempts=3)

        assert load.call_count == 3
        # One sleep fewer than attempts — no backoff after the final failure.
        assert sleep.call_args_list == [mock.call(2), mock.call(4)]

    @pytest.mark.parametrize(
        "error",
        [
            # A revoked/expired credential surfaces as RefreshError, not TransportError — it must
            # not be retried as if it were transient (it's handled as non-retryable elsewhere).
            google_auth_exceptions.RefreshError("invalid_grant"),
            ValueError("boom"),
        ],
    )
    def test_non_transient_error_is_not_retried(self, error):
        load = mock.Mock(side_effect=error)

        with mock.patch(_CLIENT_PATH) as ga_client, mock.patch(_SLEEP_PATH) as sleep:
            ga_client.load_from_dict = load
            with pytest.raises(type(error)):
                _load_client_with_transient_retry({"refresh_token": "x"})

        assert load.call_count == 1
        assert sleep.call_args_list == []


class TestTransientClientInitErrorDetection:
    @pytest.mark.parametrize(
        "exc, expected",
        [
            (google_auth_exceptions.TransportError("connection reset by peer"), True),
            # 502 Bad Gateway from the token endpoint: a RefreshError google-auth does not flag
            # retryable, but a transient server-side blip we ride out via its message signature.
            (google_auth_exceptions.RefreshError(_BAD_GATEWAY_TOKEN_ENDPOINT_BODY), True),
            # 500/503/504/408/429 token-endpoint responses arrive as a RefreshError google-auth
            # already flags retryable.
            (google_auth_exceptions.RefreshError("server_error", retryable=True), True),
            # Auth rejections also surface as RefreshError but are not transient — they must not be
            # ridden out in-process (they route through the non-retryable handling elsewhere).
            (google_auth_exceptions.RefreshError("invalid_grant: Token has been expired or revoked."), False),
            (google_auth_exceptions.RefreshError("access_not_configured"), False),
            (ValueError("boom"), False),
        ],
    )
    def test_is_transient_client_init_error(self, exc, expected):
        assert _is_transient_client_init_error(exc) is expected


class _StatusCodeRpcError(grpc.RpcError):
    """A raw gRPC error whose ``code()`` reports a given ``StatusCode`` (``_InactiveRpcError`` shape)."""

    def __init__(self, status_code: grpc.StatusCode, message: str = ""):
        self._status_code = status_code
        self._message = message

    def code(self) -> grpc.StatusCode:
        return self._status_code

    def __str__(self) -> str:
        return self._message


def _grpc_unavailable_error() -> grpc.RpcError:
    return _StatusCodeRpcError(grpc.StatusCode.UNAVAILABLE)


def _grpc_resource_exhausted_error(message: str = "") -> grpc.RpcError:
    return _StatusCodeRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, message)


def _google_ads_exception_wrapping(grpc_error: grpc.RpcError) -> GoogleAdsException:
    """A ``GoogleAdsException`` carrying a transport-level error on ``error``, the shape the SDK
    raises when it can pull an ads ``failure`` from the trailing metadata alongside the gRPC status.
    """
    return GoogleAdsException(error=grpc_error, call=None, failure=None, request_id="req-1")


def _grpc_internal_error() -> grpc.RpcError:
    return _StatusCodeRpcError(grpc.StatusCode.INTERNAL)


class TestTransientGrpcErrorDetection:
    @pytest.mark.parametrize(
        "exc, expected",
        [
            (google_api_exceptions.ServiceUnavailable("502:Bad Gateway"), True),
            (_grpc_unavailable_error(), True),
            # The SDK wraps the transport status in a GoogleAdsException when an ads failure rides
            # along (e.g. a backend DEADLINE_EXCEEDED) — still transient, so we unwrap it.
            (_google_ads_exception_wrapping(_grpc_unavailable_error()), True),
            # gRPC INTERNAL ("Internal error encountered.") is a transient Google-side blip — the
            # gapic wrapper and the raw _InactiveRpcError must both be ridden out in-process.
            (google_api_exceptions.InternalServerError("500 Internal error encountered."), True),
            (_grpc_internal_error(), True),
            # A quota/rate-limit RESOURCE_EXHAUSTED ("Resource has been exhausted (e.g. check
            # quota).") is Google-flagged retryable — both the gapic wrapper (whose ``code`` is an
            # HTTP int, not a callable ``StatusCode``) and the raw _InactiveRpcError must be ridden out.
            (google_api_exceptions.ResourceExhausted("Resource has been exhausted (e.g. check quota)."), True),
            (_grpc_resource_exhausted_error("Resource has been exhausted (e.g. check quota)."), True),
            # The SDK can also wrap a RESOURCE_EXHAUSTED transport status in a GoogleAdsException — the
            # unwrapped raw _InactiveRpcError then takes the ``code()`` path with the signature guard.
            (
                _google_ads_exception_wrapping(
                    _grpc_resource_exhausted_error("Resource has been exhausted (e.g. check quota).")
                ),
                True,
            ),
            # A client-side "Received message larger than max" abort is RESOURCE_EXHAUSTED too, but is
            # deterministic — it must not be retried in-process regardless of which shape it arrives as.
            (
                google_api_exceptions.ResourceExhausted("Received message larger than max (90000000 vs. 67108864)"),
                False,
            ),
            (_grpc_resource_exhausted_error("Received message larger than max (90000000 vs. 67108864)"), False),
            (
                _google_ads_exception_wrapping(
                    _grpc_resource_exhausted_error("Received message larger than max (90000000 vs. 67108864)")
                ),
                False,
            ),
            # A bare UNKNOWN status carrying Google's own auth-backend hiccup message is a confirmed
            # transient backend incident, not a rejected credential — ride it out in-process.
            (google_api_exceptions.Unknown("Authentication backend unknown error."), True),
            # A bare UNKNOWN status carrying "Stream removed" is a peer-initiated HTTP/2 stream reset
            # (e.g. a load balancer recycling the connection), not an application failure — ride it
            # out in-process the same way.
            (google_api_exceptions.Unknown("Stream removed"), True),
            # Any other UNKNOWN-status error must not be retried blindly — the status alone is too
            # broad a signal, so only the specific known message is treated as transient.
            (google_api_exceptions.Unknown("Some other unrelated backend failure."), False),
            # A different gapic error must not be treated as transient.
            (google_api_exceptions.PermissionDenied("PERMISSION_DENIED"), False),
            # Google Ads API errors carry no transient gRPC status — they route through the existing
            # INVALID_PAGE_TOKEN / GoogleAdsException handling, not the transient retry.
            (_google_ads_exception(RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN), False),
            (ValueError("boom"), False),
        ],
    )
    def test_is_transient_grpc_error(self, exc, expected):
        assert _is_transient_grpc_error(exc) is expected


class _FlakyService:
    """Raises a transient error for the first ``fail_times`` calls, then serves one page."""

    def __init__(self, page: SimpleNamespace, error: BaseException, fail_times: int):
        self.page = page
        self.error = error
        self.fail_times = fail_times
        self.calls = 0

    def search(self, request: dict, timeout: float | None = None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        return SimpleNamespace(pages=iter([self.page]))


class TestSearchTransientRetry:
    @pytest.mark.parametrize(
        "error",
        [
            google_api_exceptions.ServiceUnavailable("502:Bad Gateway"),
            _grpc_unavailable_error(),
            _google_ads_exception_wrapping(_grpc_unavailable_error()),
            google_api_exceptions.InternalServerError("500 Internal error encountered."),
            _grpc_internal_error(),
            google_api_exceptions.ResourceExhausted("Resource has been exhausted (e.g. check quota)."),
            _grpc_resource_exhausted_error("Resource has been exhausted (e.g. check quota)."),
            _google_ads_exception_wrapping(
                _grpc_resource_exhausted_error("Resource has been exhausted (e.g. check quota).")
            ),
        ],
    )
    def test_rides_out_transient_error(self, error):
        service = _FlakyService(_single_page(), error=error, fail_times=2)
        manager = _FakeResumableManager(saved_token=None)

        with mock.patch("products.warehouse_sources.sources.google_ads.google_ads.time.sleep") as sleep:
            tables = list(
                _search_as_arrow_tables(
                    service=service,  # type: ignore[arg-type]
                    customer_id="1234567890",
                    query="SELECT campaign.name FROM campaign",
                    table=_single_row_table(),
                    resumable_source_manager=manager,  # type: ignore[arg-type]
                )
            )

        # Two transient failures were retried, then the page was served — no data lost.
        assert service.calls == 3
        # Backoff grows per attempt per `min(2 * attempt, 30)`: 2s after the 1st failure, 4s after the 2nd.
        assert sleep.call_args_list == [mock.call(2), mock.call(4)]
        assert [t.to_pylist() for t in tables] == [[{"campaign_name": "Acme"}]]

    def test_persistent_unavailable_is_reraised_for_temporal_to_retry(self):
        service = _FlakyService(
            _single_page(), error=google_api_exceptions.ServiceUnavailable("502:Bad Gateway"), fail_times=99
        )
        manager = _FakeResumableManager(saved_token=None)

        with mock.patch("products.warehouse_sources.sources.google_ads.google_ads.time.sleep") as sleep:
            with pytest.raises(google_api_exceptions.ServiceUnavailable):
                list(
                    _search_as_arrow_tables(
                        service=service,  # type: ignore[arg-type]
                        customer_id="1234567890",
                        query="SELECT campaign.name FROM campaign",
                        table=_single_row_table(),
                        resumable_source_manager=manager,  # type: ignore[arg-type]
                    )
                )

        # Bounded attempts: it gives up rather than looping forever, leaving Temporal to retry.
        assert service.calls == 4
        # Backed off between each attempt (2s, 4s, 6s) but not after the final attempt that re-raises.
        assert sleep.call_args_list == [mock.call(2), mock.call(4), mock.call(6)]

    def test_non_transient_error_is_not_retried(self):
        service = _FlakyService(_single_page(), error=ValueError("boom"), fail_times=99)
        manager = _FakeResumableManager(saved_token=None)

        with mock.patch("products.warehouse_sources.sources.google_ads.google_ads.time.sleep") as sleep:
            with pytest.raises(ValueError):
                list(
                    _search_as_arrow_tables(
                        service=service,  # type: ignore[arg-type]
                        customer_id="1234567890",
                        query="SELECT campaign.name FROM campaign",
                        table=_single_row_table(),
                        resumable_source_manager=manager,  # type: ignore[arg-type]
                    )
                )

        # First call raises and propagates immediately — no retry, no backoff.
        assert service.calls == 1
        assert sleep.call_count == 0


_MANAGER_CUSTOMER_ID = "1112223333"
_CLIENT_CUSTOMER_ID = "1234567890"


def _grpc_permission_denied_error() -> grpc.RpcError:
    return _StatusCodeRpcError(grpc.StatusCode.PERMISSION_DENIED, "The caller does not have permission")


def _user_permission_denied_failure() -> GoogleAdsException:
    failure = GoogleAdsFailure(
        errors=[
            GoogleAdsError(
                error_code=ErrorCode(
                    authorization_error=AuthorizationErrorEnum.AuthorizationError.USER_PERMISSION_DENIED
                ),
                message="User doesn't have permission to access customer.",
            )
        ]
    )
    return GoogleAdsException(error=None, call=None, failure=failure, request_id="req-1")


class _FakeSearchService:
    def __init__(self, client: "_FakeGoogleAdsClient", login_customer_id: str | None):
        self._client = client
        # The header is baked in when the service is built, as the real SDK does.
        self._login_customer_id = login_customer_id

    def search(self, request: dict, timeout: float | None = None):
        customer_id = request["customer_id"]
        self._client.searches.append((customer_id, self._login_customer_id))

        clients_under_request_target = self._client.manager_of.get(customer_id)
        if clients_under_request_target is not None and "customer_client" in request["query"]:
            hits = [client for client in clients_under_request_target if client in request["query"]]
            return SimpleNamespace(pages=iter([SimpleNamespace(results=[SimpleNamespace()] * len(hits))]))

        reachable = self._client.manager_of.get(self._login_customer_id or "", [])
        if customer_id not in reachable:
            raise _google_ads_exception_wrapping(_grpc_permission_denied_error())
        return SimpleNamespace(pages=iter([self._client.page]))


class _FakeGoogleAdsClient:
    """Stand-in for ``GoogleAdsClient`` that refuses a client account without a login-customer-id.

    ``manager_of`` maps a manager account to the client accounts under it, which is both what the
    ``customer_client`` lookup reports and what the login is allowed to request.
    """

    def __init__(self, *, accessible: list[str], manager_of: dict[str, list[str]], page: SimpleNamespace):
        self.login_customer_id: str | None = None
        self.accessible = accessible
        self.manager_of = manager_of
        self.page = page
        self.searches: list[tuple[str, str | None]] = []

    def get_service(self, name: str, version: str | None = None, interceptors: object = None):
        if name == "CustomerService":
            return SimpleNamespace(
                list_accessible_customers=lambda timeout=None: SimpleNamespace(
                    resource_names=[f"customers/{customer_id}" for customer_id in self.accessible]
                )
            )
        return _FakeSearchService(self, self.login_customer_id)


class TestPermissionDeniedDetection:
    @pytest.mark.parametrize(
        "exc, expected",
        [
            # The production shape: the SDK wraps the transport status in a GoogleAdsException, so the
            # PERMISSION_DENIED status lives on the wrapped error rather than the exception itself.
            (_google_ads_exception_wrapping(_grpc_permission_denied_error()), True),
            (_grpc_permission_denied_error(), True),
            (google_api_exceptions.PermissionDenied("403 The caller does not have permission"), True),
            # Google can also report it only at the ads level, with no transport status to unwrap.
            (_user_permission_denied_failure(), True),
            # A transient blip must not send us hunting for a manager account.
            (_google_ads_exception_wrapping(_grpc_unavailable_error()), False),
            (_google_ads_exception(RequestErrorEnum.RequestError.INVALID_PAGE_TOKEN), False),
            (ValueError("boom"), False),
        ],
    )
    def test_is_permission_denied_error(self, exc, expected):
        assert _is_permission_denied_error(exc) is expected


class TestLoginCustomerIdRecovery:
    def test_retries_as_the_manager_account_that_can_reach_the_customer(self):
        # A client account the login only reaches through a manager: without the login-customer-id
        # header Google refuses every request, so the sync has to find the manager and retry.
        client = _FakeGoogleAdsClient(
            accessible=[_MANAGER_CUSTOMER_ID],
            manager_of={_MANAGER_CUSTOMER_ID: [_CLIENT_CUSTOMER_ID]},
            page=_single_page(),
        )
        service = GoogleAdsSearchService(client, "v25", _CLIENT_CUSTOMER_ID)

        tables = list(
            _search_as_arrow_tables(
                service=service,
                customer_id=_CLIENT_CUSTOMER_ID,
                query="SELECT campaign.name FROM campaign",
                table=_single_row_table(),
                resumable_source_manager=_FakeResumableManager(saved_token=None),  # type: ignore[arg-type]
            )
        )

        # The rows landed, and the successful request carried the manager as its login-customer-id.
        assert [t.to_pylist() for t in tables] == [[{"campaign_name": "Acme"}]]
        assert client.searches[-1] == (_CLIENT_CUSTOMER_ID, _MANAGER_CUSTOMER_ID)

    def test_permission_denied_propagates_when_no_accessible_manager_reaches_the_customer(self):
        # Access really is gone: no accessible account can reach the customer, so the error must
        # surface for the non-retryable handling instead of being retried forever.
        client = _FakeGoogleAdsClient(
            accessible=[_MANAGER_CUSTOMER_ID],
            manager_of={_MANAGER_CUSTOMER_ID: ["9999999999"]},
            page=_single_page(),
        )
        service = GoogleAdsSearchService(client, "v25", _CLIENT_CUSTOMER_ID)

        with pytest.raises(GoogleAdsException):
            list(
                _search_as_arrow_tables(
                    service=service,
                    customer_id=_CLIENT_CUSTOMER_ID,
                    query="SELECT campaign.name FROM campaign",
                    table=_single_row_table(),
                    resumable_source_manager=_FakeResumableManager(saved_token=None),  # type: ignore[arg-type]
                )
            )

        # The sync request was tried once and not repeated, and no bogus header was left behind.
        assert [search for search in client.searches if search[0] == _CLIENT_CUSTOMER_ID] == [
            (_CLIENT_CUSTOMER_ID, None)
        ]
        assert client.login_customer_id is None

    @pytest.mark.parametrize(
        "accessible, manager_of, customer_id, expected_valid",
        [
            # The account picker offers client accounts under a manager; the MCC toggle stays off.
            ([_MANAGER_CUSTOMER_ID], {_MANAGER_CUSTOMER_ID: [_CLIENT_CUSTOMER_ID]}, "123-456-7890", True),
            ([_CLIENT_CUSTOMER_ID], {}, _CLIENT_CUSTOMER_ID, True),
            ([_MANAGER_CUSTOMER_ID], {_MANAGER_CUSTOMER_ID: ["9999999999"]}, _CLIENT_CUSTOMER_ID, False),
            ([], {}, _CLIENT_CUSTOMER_ID, False),
        ],
        ids=["client_under_manager", "directly_accessible", "no_manager_reaches_it", "no_accounts"],
    )
    def test_validate_credentials_accepts_a_client_account_reachable_through_a_manager(
        self, accessible, manager_of, customer_id, expected_valid
    ):
        client = _FakeGoogleAdsClient(accessible=accessible, manager_of=manager_of, page=_single_page())
        config = GoogleAdsSourceConfig(customer_id=customer_id, google_ads_integration_id=1)

        with mock.patch(f"{_GOOGLE_ADS_MODULE}.google_ads_client", return_value=client):
            ok, message = GoogleAdsSource().validate_credentials(config, team_id=1)

        assert ok is expected_valid
        if expected_valid:
            assert message is None
        else:
            assert message is not None
            assert "can't access this customer ID" in message
            assert customer_id not in message
        assert client.login_customer_id is None


class _FlakyFieldService:
    """Raises a transient error for the first ``fail_times`` calls, then returns a fields pager."""

    def __init__(self, pager: object, error: BaseException, fail_times: int):
        self.pager = pager
        self.error = error
        self.fail_times = fail_times
        self.calls = 0

    def search_google_ads_fields(self, query: str, timeout: float | None = None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        return self.pager


class TestSearchFieldsTransientRetry:
    @pytest.mark.parametrize(
        "error",
        [
            google_api_exceptions.ServiceUnavailable("502:Bad Gateway"),
            _grpc_unavailable_error(),
            _google_ads_exception_wrapping(_grpc_unavailable_error()),
            # The reported failure: gRPC INTERNAL ("Internal error encountered.") during schema
            # discovery, arriving both as the gapic wrapper and the raw _InactiveRpcError.
            google_api_exceptions.InternalServerError("500 Internal error encountered."),
            _grpc_internal_error(),
        ],
    )
    def test_rides_out_transient_error(self, error):
        pager = object()
        service = _FlakyFieldService(pager, error=error, fail_times=2)

        with mock.patch(_SLEEP_PATH) as sleep:
            result = _search_fields_with_transient_retry(service, "select name from x")  # type: ignore[arg-type]

        assert result is pager
        # Two transient failures retried, then the pager was returned.
        assert service.calls == 3
        assert sleep.call_args_list == [mock.call(2), mock.call(4)]

    def test_persistent_internal_is_reraised_for_temporal_to_retry(self):
        service = _FlakyFieldService(
            object(), error=google_api_exceptions.InternalServerError("500 Internal error encountered."), fail_times=99
        )

        with mock.patch(_SLEEP_PATH) as sleep:
            with pytest.raises(google_api_exceptions.InternalServerError):
                _search_fields_with_transient_retry(service, "select name from x")  # type: ignore[arg-type]

        # Bounded attempts: it gives up rather than looping forever, leaving Temporal to retry.
        assert service.calls == 4
        assert sleep.call_args_list == [mock.call(2), mock.call(4), mock.call(6)]

    def test_non_transient_error_is_not_retried(self):
        service = _FlakyFieldService(object(), error=ValueError("boom"), fail_times=99)

        with mock.patch(_SLEEP_PATH) as sleep:
            with pytest.raises(ValueError):
                _search_fields_with_transient_retry(service, "select name from x")  # type: ignore[arg-type]

        assert service.calls == 1
        assert sleep.call_count == 0


_INTEGRATION_GET_PATH = (
    "products.warehouse_sources.sources.google_ads.google_ads.IntegrationManager.google_ads.oauth.get"
)
_CLOSE_CONNECTIONS_PATH = "products.warehouse_sources.sources.google_ads.google_ads.close_old_connections"


class TestGetIntegrationDbResilience:
    def test_retries_once_on_dropped_connection_then_succeeds(self):
        integration = object()
        get = mock.Mock(side_effect=[OperationalError("server closed the connection unexpectedly"), integration])

        with (
            mock.patch(_INTEGRATION_GET_PATH, get),
            mock.patch(_CLOSE_CONNECTIONS_PATH) as close,
            mock.patch(_SLEEP_PATH),
        ):
            result = _get_integration(integration_id=1, team_id=2)

        assert result is integration
        assert get.call_count == 2
        # Evicted up front, then again after the failed query marked the connection unusable.
        assert close.call_count == 2

    def test_rides_out_pool_wait_timeout_then_succeeds(self):
        integration = object()
        # A saturated connection pooler rejects the query with a wait timeout (surfaced as an
        # OperationalError); the previous immediate single retry hit the same saturation, so we
        # back off and retry a few times before giving up.
        get = mock.Mock(
            side_effect=[
                OperationalError("query_wait_timeout"),
                OperationalError("query_wait_timeout"),
                integration,
            ]
        )

        with (
            mock.patch(_INTEGRATION_GET_PATH, get),
            mock.patch(_CLOSE_CONNECTIONS_PATH),
            mock.patch(_SLEEP_PATH) as sleep,
        ):
            result = _get_integration(integration_id=1, team_id=2)

        assert result is integration
        assert get.call_count == 3
        # Backoff grows per attempt per `min(2 * attempt, 30)`: 2s after the 1st failure, 4s after the 2nd.
        assert sleep.call_args_list == [mock.call(2), mock.call(4)]

    def test_reraises_after_exhausting_attempts(self):
        get = mock.Mock(side_effect=OperationalError("query_wait_timeout"))

        with (
            mock.patch(_INTEGRATION_GET_PATH, get),
            mock.patch(_CLOSE_CONNECTIONS_PATH),
            mock.patch(_SLEEP_PATH) as sleep,
        ):
            with pytest.raises(OperationalError):
                _get_integration(integration_id=1, team_id=2)

        # Bounded attempts: it gives up rather than looping forever, leaving Temporal to retry.
        assert get.call_count == 4
        # Backed off between each attempt (2s, 4s, 6s) but not after the final attempt that re-raises.
        assert sleep.call_args_list == [mock.call(2), mock.call(4), mock.call(6)]

    def test_missing_integration_is_not_retried(self):
        get = mock.Mock(side_effect=IntegrationNotFound("SDK text"))

        with mock.patch(_INTEGRATION_GET_PATH, get), mock.patch(_CLOSE_CONNECTIONS_PATH):
            with pytest.raises(IntegrationNotFound, match="^Integration not found: 1$"):
                _get_integration(integration_id=1, team_id=2)

        # A deleted connection row is non-retryable elsewhere — don't mask it as a transient drop.
        assert get.call_count == 1

    def test_no_retry_on_success(self):
        integration = object()
        get = mock.Mock(return_value=integration)

        with mock.patch(_INTEGRATION_GET_PATH, get), mock.patch(_CLOSE_CONNECTIONS_PATH) as close:
            result = _get_integration(integration_id=1, team_id=2)

        assert result is integration
        assert get.call_count == 1
        assert close.call_count == 1


class TestOverviewStatsSchemas:
    # Overview stats tables exist to recover cost that click-type segmentation drops: requesting
    # segments.click_type makes Google omit cost not yet attributed to a click type, so summed cost
    # reads low for recent days. Each overview must equal its *_stats counterpart minus that one
    # segment, while staying incremental on segments.date.
    @pytest.mark.parametrize(
        "overview_alias, stats_alias",
        [
            ("ad_overview_stats", "ad_stats"),
            ("ad_group_overview_stats", "ad_group_stats"),
        ],
    )
    def test_overview_equals_stats_table_without_click_type(self, overview_alias, stats_alias):
        overview = RESOURCE_SCHEMAS[overview_alias]
        stats = RESOURCE_SCHEMAS[stats_alias]

        assert "segments.click_type" not in overview["field_names"]
        assert "segments.click_type" not in overview["primary_key"]
        assert overview["resource_name"] == stats["resource_name"]
        assert overview["field_names"] == [f for f in stats["field_names"] if f != "segments.click_type"]
        assert overview["primary_key"] == [k for k in stats["primary_key"] if k != "segments.click_type"]
        assert overview["filter_field_names"] == [("segments.date", IncrementalFieldType.Date)]


_SOURCE_MODULE = "products.warehouse_sources.sources.google_ads.source"


class TestGetOAuthAccountsCaching:
    def test_distinct_search_terms_reuse_one_hierarchy_walk(self):
        # The whole account list comes from one expensive walk (listAccessibleCustomers + a searchStream
        # per accessible root) that ignores `search`. Keying the cache on the search term would repeat
        # that walk for every distinct query; the walk must run once and be filtered in memory.
        cache.clear()
        source = GoogleAdsSource()
        accounts = [
            {"id": "1234567890", "name": "Acme Corp", "level": None, "parent_id": "1234567890", "manager": False},
            {"id": "9876543210", "name": "Beta Client", "level": None, "parent_id": "9876543210", "manager": False},
        ]
        integration = mock.Mock(errors=None)

        with (
            mock.patch.object(GoogleAdsSource, "get_oauth_integration", return_value=integration),
            mock.patch(f"{_SOURCE_MODULE}.OauthIntegration") as mock_oauth,
            mock.patch(f"{_SOURCE_MODULE}.GoogleAdsIntegration") as mock_google_ads,
        ):
            mock_oauth.return_value.access_token_expired.return_value = False
            walk = mock_google_ads.return_value.list_google_ads_accessible_accounts
            walk.return_value = accounts

            first = source.get_oauth_accounts(1, 2, search="acme")
            second = source.get_oauth_accounts(1, 2, search="beta")

        walk.assert_called_once()
        assert [account.value for account in first] == ["123-456-7890"]
        assert [account.value for account in second] == ["987-654-3210"]


class TestGetOAuthAccountsSearch:
    @pytest.mark.parametrize(
        "search, expected",
        [
            ("1234567890", ["123-456-7890"]),
            ("123-456-7890", ["123-456-7890"]),
            ("4567890", ["123-456-7890"]),
            ("acme", ["123-456-7890"]),
            ("987654", ["987-654-3210"]),
            ("555", []),
        ],
    )
    def test_customer_id_matches_with_or_without_dashes(self, search, expected):
        cache.clear()
        accounts = [
            {"id": "1234567890", "name": "Acme Corp", "level": None, "parent_id": "1234567890", "manager": False},
            {"id": "9876543210", "name": "Beta Client", "level": None, "parent_id": "9876543210", "manager": False},
        ]
        integration = mock.Mock(errors=None)

        with (
            mock.patch.object(GoogleAdsSource, "get_oauth_integration", return_value=integration),
            mock.patch(f"{_SOURCE_MODULE}.OauthIntegration") as mock_oauth,
            mock.patch(f"{_SOURCE_MODULE}.GoogleAdsIntegration") as mock_google_ads,
        ):
            mock_oauth.return_value.access_token_expired.return_value = False
            mock_google_ads.return_value.list_google_ads_accessible_accounts.return_value = accounts
            result = GoogleAdsSource().get_oauth_accounts(1, 2, search=search)

        assert [account.value for account in result] == expected


class TestGetOAuthAccountsHierarchy:
    def test_maps_the_hierarchy_and_groups_only_the_first_level(self):
        # `parent_id` is the accessible root the hierarchy walk started from, not the direct manager,
        # so it names the true parent only one level down. A client of a sub-manager must not claim
        # to sit under the root.
        cache.clear()
        listed = [
            {"parent_id": "6501924158", "id": "6501924158", "level": None, "name": "Example Corp", "manager": True},
            {"parent_id": "6501924158", "id": "1234567890", "level": "1", "name": "Client One", "manager": False},
            {"parent_id": "6501924158", "id": "2222222222", "level": "1", "name": "Sub Manager", "manager": True},
            {"parent_id": "6501924158", "id": "5555555555", "level": "2", "name": "Deep Client", "manager": False},
        ]
        integration = mock.Mock(errors=None)

        with (
            mock.patch.object(GoogleAdsSource, "get_oauth_integration", return_value=integration),
            mock.patch(f"{_SOURCE_MODULE}.OauthIntegration") as mock_oauth,
            mock.patch(f"{_SOURCE_MODULE}.GoogleAdsIntegration") as mock_google_ads,
        ):
            mock_oauth.return_value.access_token_expired.return_value = False
            mock_google_ads.return_value.list_google_ads_accessible_accounts.return_value = listed
            accounts = GoogleAdsSource().get_oauth_accounts(1, 2)

        # Stored dashed as the Google Ads UI shows it; clean_customer_id normalizes to bare at the API boundary.
        assert accounts == [
            IntegrationAccount(
                value="650-192-4158",
                display_name="Example Corp",
                is_primary=True,
                badges=("Manager",),
                secondary_text="6501924158",
            ),
            IntegrationAccount(
                value="123-456-7890", display_name="Client One", group="Example Corp", secondary_text="1234567890"
            ),
            IntegrationAccount(
                value="222-222-2222",
                display_name="Sub Manager",
                badges=("Manager",),
                group="Example Corp",
                secondary_text="2222222222",
            ),
            IntegrationAccount(value="555-555-5555", display_name="Deep Client", secondary_text="5555555555"),
        ]


class TestGetOAuthAccountsNetworkErrorHandling:
    @pytest.mark.parametrize(
        "network_error",
        [
            requests.exceptions.ReadTimeout("read timed out"),
            requests.exceptions.ConnectionError("connection reset"),
        ],
    )
    def test_transient_network_error_becomes_actionable(self, network_error):
        # list_google_ads_accessible_accounts retries a transient blip internally, so this exception means
        # every attempt failed. Previously nothing here caught it, so it propagated as an unhandled 500
        # instead of the same actionable error the credential-rejection path already raises.
        cache.clear()
        source = GoogleAdsSource()
        integration = mock.Mock(errors=None)

        with (
            mock.patch.object(GoogleAdsSource, "get_oauth_integration", return_value=integration),
            mock.patch(f"{_SOURCE_MODULE}.OauthIntegration") as mock_oauth,
            mock.patch(f"{_SOURCE_MODULE}.GoogleAdsIntegration") as mock_google_ads,
        ):
            mock_oauth.return_value.access_token_expired.return_value = False
            mock_google_ads.return_value.list_google_ads_accessible_accounts.side_effect = network_error

            with pytest.raises(IntegrationAccountListingError):
                source.get_oauth_accounts(1, 2)


class TestGetOAuthAccountsPermissionErrors:
    @pytest.mark.parametrize(
        "body, expected",
        [
            (
                '{"error": {"status": "PERMISSION_DENIED", "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}',
                "allow Google Ads access when Google asks",
            ),
            ('{"error": {"status": "PERMISSION_DENIED"}}', "Google rejected the credentials"),
        ],
    )
    def test_forbidden_listing_names_the_fix(self, body, expected):
        cache.clear()
        integration = mock.Mock(errors=None, kind="google-ads", sensitive_config={"access_token": "token"})

        with (
            mock.patch.object(GoogleAdsSource, "get_oauth_integration", return_value=integration),
            mock.patch(f"{_SOURCE_MODULE}.OauthIntegration") as mock_oauth,
            mock.patch(
                "posthog.models.integration.google_ads.requests.request",
                return_value=mock.Mock(status_code=403, text=body),
            ),
        ):
            mock_oauth.return_value.access_token_expired.return_value = False

            with pytest.raises(IntegrationAccountListingError, match=expected):
                GoogleAdsSource().get_oauth_accounts(1, 2)


class TestGetOAuthAccountsQuotaExhausted:
    def test_rate_limited_listing_is_actionable(self):
        # A 429 RESOURCE_EXHAUSTED isn't retried automatically here, unlike the sync path's
        # Temporal activity retries, so it must become the same actionable, catchable error the
        # other listing failures raise rather than an unhandled 500.
        cache.clear()
        integration = mock.Mock(errors=None, kind="google-ads", sensitive_config={"access_token": "token"})
        body = (
            '{"error": {"status": "RESOURCE_EXHAUSTED", "message": "Resource has been exhausted (e.g. check quota)."}}'
        )

        with (
            mock.patch.object(GoogleAdsSource, "get_oauth_integration", return_value=integration),
            mock.patch(f"{_SOURCE_MODULE}.OauthIntegration") as mock_oauth,
            mock.patch(
                "posthog.models.integration.google_ads.requests.request",
                return_value=mock.Mock(status_code=429, text=body),
            ),
        ):
            mock_oauth.return_value.access_token_expired.return_value = False

            with pytest.raises(IntegrationAccountListingError, match="rate-limited"):
                GoogleAdsSource().get_oauth_accounts(1, 2)


class _DrainClock:
    """A monotonic clock the test drives itself, one second per window drained.

    Reading it never advances it, and the harness swaps `google_ads.time` wholesale: patching
    `time.monotonic` instead reaches every other caller of the stdlib module.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def tick(self) -> None:
        self.now += 1


class TestGoogleAdsQueryConstruction:
    _MODULE = "products.warehouse_sources.sources.google_ads.google_ads"

    def _stats_table(self) -> GoogleAdsTable:
        return GoogleAdsTable(
            name="campaign_stats",
            alias="campaign_stats",
            columns=[_string_column("campaign.id"), _string_column("segments.date")],
            parents=None,
            requires_filter=True,
            primary_key=["campaign_id", "segments_date"],
            should_sync_default=True,
            description=None,
        )

    def _run_source(
        self,
        table: GoogleAdsTable,
        *,
        api_version: str = "v23",
        window_rows: dict[str, int] | None = None,
        earliest_date: str | None = None,
        **source_kwargs,
    ):
        from products.warehouse_sources.sources.google_ads.google_ads import google_ads_source

        queries: list[str] = []
        clock = _DrainClock()

        def fake_search(*args, **kwargs):
            clock.tick()
            # The production code calls positionally; pull `query` (3rd positional) either way.
            query = kwargs.get("query", args[2] if len(args) > 2 else "")
            queries.append(query)
            rows = 0
            if window_rows is not None:
                match = re.search(r">= '(\d{4}-\d{2}-\d{2})'", query or "")
                if match:
                    rows = window_rows.get(match.group(1), 0)
            # `_search_as_arrow_tables` only yields non-empty tables, so an empty window yields nothing.
            return iter([_pa_table_with_rows(rows)] if rows else [])

        assert table.alias is not None
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)

        def fake_probe(_service, request):
            queries.append(request["query"])
            if earliest_date is None:
                return iter([])
            row = mock.Mock()
            row.segments.date = earliest_date
            return iter([row])

        with (
            mock.patch(f"{self._MODULE}.get_schemas", return_value={table.alias: table}),
            mock.patch(f"{self._MODULE}.google_ads_client"),
            mock.patch(f"{self._MODULE}._search_as_arrow_tables", side_effect=fake_search),
            mock.patch(f"{self._MODULE}._search_with_transient_retry", side_effect=fake_probe),
            mock.patch(f"{self._MODULE}.time", SimpleNamespace(monotonic=clock.monotonic, sleep=time.sleep)),
        ):
            response = google_ads_source(
                config,
                table.alias,
                team_id=1,
                resumable_source_manager=mock.Mock(),
                api_version=api_version,
                **source_kwargs,
            )
            list(typing.cast(collections.abc.Iterable, response.items()))
        return response, queries

    def test_established_cursor_drains_in_bounded_windows(self):
        # An established cursor on a report table is drained in bounded date windows, not the
        # open-ended `< 2100` scan that re-extracted the whole backlog every run and OOM-spiralled.
        with time_machine.travel("2026-07-17", tick=False):
            response, queries = self._run_source(
                self._stats_table(),
                should_use_incremental_field=True,
                db_incremental_field_last_value=dt.date(2026, 4, 2),
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        assert queries[0] == (
            "SELECT campaign.id,segments.date FROM campaign_stats "
            "WHERE segments.date >= '2026-04-02' AND segments.date < '2026-04-09' "
            "ORDER BY segments.date ASC"
        )
        assert all("2100-01-01" not in q for q in queries)
        assert response.sort_mode is None

    def test_lookback_overlap_cannot_consume_a_whole_run(self):
        # Spending the whole budget on lookback overlap leaves the cursor unmoved, so the next run
        # repeats it and a schema behind by more than its lookback never advances.
        with time_machine.travel("2026-07-17", tick=False):
            # A budget of zero: the overlap alone would end the run before any new ground.
            with mock.patch(f"{self._MODULE}.GOOGLE_ADS_MAX_DRAIN_SECONDS", 0):
                _response, queries = self._run_source(
                    self._stats_table(),
                    should_use_incremental_field=True,
                    # A 2026-05-04 cursor, already shifted back 30 days by the caller.
                    db_incremental_field_last_value=dt.date(2026, 4, 4),
                    db_incremental_field_last_value_before_lookback=dt.date(2026, 5, 4),
                    incremental_field="segments.date",
                    incremental_field_type=IncrementalFieldType.Date,
                    window_rows=dict.fromkeys(
                        (
                            # Overlap the lookback re-reads.
                            "2026-04-04",
                            "2026-04-11",
                            "2026-04-18",
                            "2026-04-25",
                            # New ground past the cursor.
                            "2026-05-02",
                            "2026-05-09",
                        ),
                        5,
                    ),
                )

        assert queries[0].startswith(
            "SELECT campaign.id,segments.date FROM campaign_stats WHERE segments.date >= '2026-04-04'"
        )
        # The first window starting strictly past the cursor, so its rows are all new ground.
        assert "segments.date >= '2026-05-09'" in queries[-1]

    def test_a_straddling_window_of_only_overlap_rows_cannot_stop_the_drain(self):
        # The same stall via a straddling window: it can hold only rows at or before the cursor, so
        # arming on `window_end` rather than `start` stops the run with the cursor unmoved.
        cursor = dt.date(2026, 1, 1)
        w = GOOGLE_ADS_INCREMENTAL_WINDOW_DAYS
        # The pre-lookback cursor is 2026-01-31, straddled by the window starting 2026-01-29.
        overlap_and_straddle = {(cursor + dt.timedelta(days=w * i)).isoformat(): 1 for i in range(5)}
        data_past_gap = cursor + dt.timedelta(days=w * 22)  # 2026-06-04, after a run of empty windows
        # One second per window drained against a two-second budget: it is spent long before the
        # walk reaches the data, so only refusing to arm on the straddle keeps the run going.
        with time_machine.travel("2026-12-31", tick=False):
            with mock.patch(f"{self._MODULE}.GOOGLE_ADS_MAX_DRAIN_SECONDS", 2):
                _response, queries = self._run_source(
                    self._stats_table(),
                    should_use_incremental_field=True,
                    db_incremental_field_last_value=cursor,
                    db_incremental_field_last_value_before_lookback=dt.date(2026, 1, 31),
                    incremental_field="segments.date",
                    incremental_field_type=IncrementalFieldType.Date,
                    window_rows={**overlap_and_straddle, data_past_gap.isoformat(): 1},
                )

        assert any(f"segments.date >= '{data_past_gap.isoformat()}'" in q for q in queries)

    @pytest.mark.parametrize(
        "history_start,expected_start",
        [
            # A run with no cursor reads the recorded range, first sync or re-import alike.
            ("2020-02-08", "2020-02-08"),
            ("2025-03-01", "2025-03-01"),
        ],
    )
    def test_drain_starts_at_the_schema_history_start(self, history_start, expected_start: str) -> None:
        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                self._stats_table(),
                should_use_incremental_field=True,
                db_incremental_field_last_value=None,
                history_start=history_start,
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        assert f"WHERE segments.date >= '{expected_start}'" in queries[0]
        assert all("LIMIT 1" not in q for q in queries), "a recorded range needs no request to locate it"
        # Windowed, not the open-ended `.. 2100` scan a first sync used to run.
        assert all("2100-01-01" not in q for q in queries)

    @pytest.mark.parametrize(
        "requested,earliest_date,expected",
        [
            # Within the span that holds rows, the stated date is what the drain reads.
            ("2022-06-01", "2020-02-08", "2022-06-01"),
            # Whitespace survives a paste from a spreadsheet.
            ("  2022-06-01  ", "2020-02-08", "2022-06-01"),
            # Before the account's first row: the walk would spend a request per empty week to reach
            # the same rows, and the budget cannot end a run that has not reached data.
            ("2015-01-01", "2020-02-08", "2020-02-08"),
            # Past today: `start` would sit beyond the loop's end, so every run imports nothing and
            # reports that as the answer.
            ("2030-01-01", "2020-02-08", "2026-07-17"),
            # An account holding nothing has no span to clamp to.
            ("2015-01-01", None, "2026-07-17"),
        ],
    )
    def test_a_stated_start_date_is_clamped_to_the_span_that_holds_rows(
        self, requested: str, earliest_date: str | None, expected: str
    ) -> None:
        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                self._stats_table(),
                should_use_incremental_field=True,
                db_incremental_field_last_value=None,
                requested_start=requested,
                # Recorded, and deliberately different: the stated date has to win over it.
                history_start=dt.datetime(2024, 1, 1, tzinfo=dt.UTC),
                earliest_date=earliest_date,
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        drain = [q for q in queries if "LIMIT 1" not in q]
        assert f"WHERE segments.date >= '{expected}'" in drain[0]

    @pytest.mark.parametrize("requested", ["last tuesday", "2020", "01/02/2020"])
    def test_an_unreadable_stated_date_falls_back_to_the_recorded_range(self, requested: str) -> None:
        # Validation rejects these at setup, so reaching the sync means a value stored before that
        # check existed. Failing the sync over it is worse than importing the range this source
        # would have had without the field.
        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                self._stats_table(),
                should_use_incremental_field=True,
                db_incremental_field_last_value=None,
                requested_start=requested,
                history_start=dt.datetime(2024, 1, 1, tzinfo=dt.UTC),
                earliest_date="2020-02-08",
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        drain = [q for q in queries if "LIMIT 1" not in q]
        assert "WHERE segments.date >= '2024-01-01'" in drain[0]

    @pytest.mark.parametrize("earliest_date,expected_start", [("2020-02-08", "2020-02-08"), (None, "2026-07-17")])
    def test_no_recorded_range_asks_the_account_where_its_rows_begin(
        self, earliest_date: str | None, expected_start: str
    ) -> None:
        # A schema that predates the recorded range reads unbounded: one request locates the start,
        # and an account holding nothing has no range to walk.
        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                self._stats_table(),
                should_use_incremental_field=True,
                db_incremental_field_last_value=None,
                history_start=None,
                earliest_date=earliest_date,
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        assert queries[0] == (
            "SELECT segments.date FROM campaign_stats "
            "WHERE segments.date >= '1970-01-01' AND segments.date < '2026-07-18' "
            "ORDER BY segments.date ASC LIMIT 1"
        )
        assert f"WHERE segments.date >= '{expected_start}'" in queries[1]

    def test_the_probe_repeats_the_resource_filter(self):
        # Five report resources append `metrics.impressions > 0`. Without it the probe reports a
        # start earlier than the first row the drain will import, and that start gets recorded.
        table = self._stats_table()
        table.extra_where = "metrics.impressions > 0"

        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                table,
                should_use_incremental_field=True,
                db_incremental_field_last_value=None,
                history_start=None,
                earliest_date="2020-02-08",
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        assert queries[0] == (
            "SELECT segments.date FROM campaign_stats "
            "WHERE segments.date >= '1970-01-01' AND segments.date < '2026-07-18' "
            "AND metrics.impressions > 0 ORDER BY segments.date ASC LIMIT 1"
        )

    @pytest.mark.parametrize(
        "skip_removed,expected_query",
        [
            (False, "SELECT ad_group_criterion.criterion_id FROM ad_group_criterion"),
            (
                True,
                "SELECT ad_group_criterion.criterion_id FROM ad_group_criterion "
                "WHERE ad_group_criterion.status != 'REMOVED'",
            ),
        ],
    )
    def test_skip_removed_filters_only_when_enabled(self, skip_removed: bool, expected_query: str) -> None:
        table = GoogleAdsTable(
            name="ad_group_criterion",
            alias="ad_group_criterion",
            columns=[_string_column("ad_group_criterion.criterion_id")],
            parents=None,
            requires_filter=False,
            primary_key=["ad_group_criterion.criterion_id"],
            should_sync_default=False,
            description=None,
            removed_filter="ad_group_criterion.status != 'REMOVED'",
        )

        _response, queries = self._run_source(table, skip_removed=skip_removed)

        assert queries == [expected_query]

    def test_full_refresh_report_table_scans_the_full_range_without_windows(self):
        # A full-refresh pipeline persists no cursor, so a budgeted windowed drain restarts from
        # the same backfill date every run and the refresh replaces the whole table with that same
        # first slice of history. The run must stay a single open-ended scan over the full range.
        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                self._stats_table(),
                should_use_incremental_field=False,
            )

        assert queries == [
            "SELECT campaign.id,segments.date FROM campaign_stats "
            "WHERE segments.date >= '1970-01-01' AND segments.date < '2100-01-01' "
            "ORDER BY segments.date ASC"
        ]

    # Parametrized so the count tracks the budget. A single case landing on five windows is the
    # same number the deleted `MAX_DATA_WINDOWS_PER_RUN = 5` produced, so it could not tell the two
    # rules apart.
    @pytest.mark.parametrize("budget,expected_windows", [(4, 4), (9, 9), (19, 19)])
    def test_a_run_takes_as_many_windows_as_the_budget_buys(self, budget: int, expected_windows: int) -> None:
        cursor = dt.date(2026, 1, 1)
        window_rows = {
            (cursor + dt.timedelta(days=GOOGLE_ADS_INCREMENTAL_WINDOW_DAYS * i)).isoformat(): 1 for i in range(40)
        }
        # One second of drain per window, so an N-second budget buys N windows.
        with time_machine.travel("2026-07-17", tick=False):
            with mock.patch(f"{self._MODULE}.GOOGLE_ADS_MAX_DRAIN_SECONDS", budget):
                _response, queries = self._run_source(
                    self._stats_table(),
                    window_rows=window_rows,
                    should_use_incremental_field=True,
                    db_incremental_field_last_value=cursor,
                    incremental_field="segments.date",
                    incremental_field_type=IncrementalFieldType.Date,
                )

        assert len(queries) == expected_windows
        assert "WHERE segments.date >= '2026-01-01' AND segments.date < '2026-01-08'" in queries[0]

    def test_empty_windows_are_crossed_within_one_run(self):
        # Data only appears in the fourth window. The three empty windows before it must be
        # traversed within the same run (not counted toward the budget, not stopping the loop), so
        # a gap in the data never permanently stalls the cursor short of the data behind it.
        cursor = dt.date(2026, 1, 1)
        data_window_start = cursor + dt.timedelta(days=GOOGLE_ADS_INCREMENTAL_WINDOW_DAYS * 3)
        window_rows = {data_window_start.isoformat(): 1}

        with time_machine.travel("2026-07-17", tick=False):
            _response, queries = self._run_source(
                self._stats_table(),
                window_rows=window_rows,
                should_use_incremental_field=True,
                db_incremental_field_last_value=cursor,
                incremental_field="segments.date",
                incremental_field_type=IncrementalFieldType.Date,
            )

        lower_bounds = [re.search(r">= '(\d{4}-\d{2}-\d{2})'", q).group(1) for q in queries]  # type: ignore[union-attr]
        assert lower_bounds[:4] == ["2026-01-01", "2026-01-08", "2026-01-15", "2026-01-22"]

    def test_dimension_table_query_has_no_order_clause(self):
        _response, queries = self._run_source(_single_row_table())

        assert "WHERE" not in queries[0]
        assert "ORDER BY" not in queries[0]


_GOOGLE_ADS_MODULE = "products.warehouse_sources.sources.google_ads.google_ads"


class TestVersionDeclaration:
    def test_v25_is_default_and_all_versions_supported(self):
        source = GoogleAdsSource()
        assert source.default_version == "v25"
        assert set(source.supported_versions) == {"v23", "v24", "v25"}

    def test_v23_deprecated_with_sunset_date(self):
        # v23 is sunsetting (February 2027), so it must carry both the deprecation flag and the sunset
        # date — the in-product banner shows the date and the v23→v25 repin migration is justified by it.
        v23_deprecation = GoogleAdsSource().get_version_deprecation("v23")
        assert v23_deprecation is not None
        assert v23_deprecation.sunset_at == dt.date(2027, 2, 1)

    def test_v24_deprecated_default_is_not(self):
        # v24 is also deprecated but has no announced sunset date yet, so it must carry the flag with a
        # None sunset; the current default (v25) must never be deprecated.
        source = GoogleAdsSource()
        v24_deprecation = source.get_version_deprecation("v24")
        assert v24_deprecation is not None
        assert v24_deprecation.sunset_at is None
        assert source.get_version_deprecation("v25") is None
        # A NULL pin resolves to the default (v25), so it must not report as deprecated.
        assert source.get_version_deprecation(None) is None

    @pytest.mark.parametrize(
        "pin, expected",
        [("v23", "v23"), ("v24", "v24"), ("v25", "v25"), (None, "v25"), ("", "v25")],
    )
    def test_resolve_api_version_honors_pin_and_defaults_to_v25(self, pin, expected):
        # A present pin is honored verbatim so an existing v23/v24 source is never silently moved; an
        # empty/missing pin falls back to the new v25 default that new sources are stamped with.
        assert GoogleAdsSource().resolve_api_version(pin) == expected


class TestReportTableMissingIncrementalField:
    @pytest.mark.parametrize(
        "incremental_field,incremental_field_type",
        [
            pytest.param(None, None, id="missing"),
            # A stored config can also carry the underscore-joined synced column name
            # (`segments_date`) instead of the queryable `segments.date` — e.g. a stale value from
            # before a schema was reconciled. Google rejects that field name outright, so it must be
            # corrected the same way a missing field is.
            pytest.param("segments_date", IncrementalFieldType.Date, id="stale_underscore_value"),
        ],
    )
    def test_incremental_report_table_with_bad_incremental_field_defaults_to_segments_date(
        self, incremental_field, incremental_field_type
    ):
        # A report table's schema can arrive flagged incremental but with no, or an invalid,
        # incremental field. Its only valid field is always segments.date, so the sync must use it
        # rather than crashing or sending Google a field it will reject.
        table = _stats_table()
        assert table.alias is not None
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        with (
            mock.patch(f"{_GOOGLE_ADS_MODULE}.get_schemas", return_value={table.alias: table}),
            mock.patch(f"{_GOOGLE_ADS_MODULE}.google_ads_client", return_value=mock.Mock()),
            mock.patch(f"{_GOOGLE_ADS_MODULE}._search_as_arrow_tables", return_value=iter([])) as search,
        ):
            response = google_ads_source(
                config,
                table.alias,
                team_id=1,
                resumable_source_manager=mock.Mock(),
                api_version="v25",
                should_use_incremental_field=True,
                incremental_field=incremental_field,
                incremental_field_type=incremental_field_type,
                db_incremental_field_last_value=dt.date.today(),
            )
            list(typing.cast(collections.abc.Iterable, response.items()))

        # The windowed drain ran (no crash) and queried on the corrected segments.date field.
        assert search.call_count >= 1
        assert "segments.date" in search.call_args_list[0].args[2]
        assert "segments_date" not in search.call_args_list[0].args[2]


class TestUnknownResource:
    def test_resource_the_worker_does_not_know_raises_a_named_error(self):
        # The web pods and the workers deploy separately, so a newly shipped table is selectable in
        # the schema picker about an hour before every worker can resolve it. A bare KeyError there
        # reports as a bug and reaches the customer as raw Python; the named error is classified
        # retryable instead.
        table = _stats_table()
        assert table.alias is not None
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        with mock.patch(f"{_GOOGLE_ADS_MODULE}.get_schemas", return_value={table.alias: table}):
            with pytest.raises(UnknownResourceError, match="a_future_report_table"):
                google_ads_source(
                    config,
                    "a_future_report_table",
                    team_id=1,
                    resumable_source_manager=mock.Mock(),
                    api_version="v25",
                )


class TestApiVersionDispatch:
    @pytest.mark.parametrize("api_version", ["v23", "v24", "v25"])
    def test_search_service_built_for_resolved_version(self, api_version):
        # The resolved pin must reach GoogleAdsService.get_service so each source syncs against the
        # version it is pinned to — the SDK's default flipped to the newest version, so an unpinned
        # call would silently move older sources to v25.
        client = mock.Mock()
        table = _single_row_table()
        assert table.alias is not None
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        with (
            mock.patch(f"{_GOOGLE_ADS_MODULE}.get_schemas", return_value={table.alias: table}),
            mock.patch(f"{_GOOGLE_ADS_MODULE}.google_ads_client", return_value=client),
            mock.patch(f"{_GOOGLE_ADS_MODULE}._search_as_arrow_tables", return_value=iter([])),
        ):
            response = google_ads_source(
                config,
                table.alias,
                team_id=1,
                resumable_source_manager=mock.Mock(),
                api_version=api_version,
            )
            list(typing.cast(collections.abc.Iterable, response.items()))

        client.get_service.assert_called_once_with("GoogleAdsService", version=api_version, interceptors=mock.ANY)

    @pytest.mark.parametrize("api_version", ["v23", "v24", "v25"])
    def test_field_service_built_for_resolved_version(self, api_version):
        # Schema discovery must also target the resolved version — before the SDK bump it relied on
        # the client default being v23, which the bump changed to the newest version.
        client = mock.Mock()
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        with (
            mock.patch(f"{_GOOGLE_ADS_MODULE}.google_ads_client", return_value=client),
            mock.patch(
                f"{_GOOGLE_ADS_MODULE}._search_fields_with_transient_retry",
                return_value=SimpleNamespace(results=[]),
            ),
            mock.patch(f"{_GOOGLE_ADS_MODULE}.RESOURCE_SCHEMAS", {}),
        ):
            get_schemas(config, team_id=1, api_version=api_version)

        client.get_service.assert_called_once_with("GoogleAdsFieldService", version=api_version, interceptors=mock.ANY)

    @pytest.mark.parametrize(
        "is_mcc, service_name",
        [(False, "CustomerService"), (True, "GoogleAdsService")],
        ids=["direct_account_probe", "mcc_account_probe"],
    )
    @pytest.mark.parametrize("pin, expected", [("v23", "v23"), ("v24", "v24"), (None, "v25")])
    def test_validate_credentials_probes_are_pinned(self, is_mcc, service_name, pin, expected):
        # Unpinned probes fall through to the SDK's newest bundled version, so a v23 source would
        # be validated against v25 and pass (or fail) on a version it never syncs with.
        client = mock.Mock()
        config = GoogleAdsSourceConfig(
            customer_id="1234567890",
            google_ads_integration_id=1,
            is_mcc_account=GoogleAdsIsMccAccountConfig(mcc_client_id="9876543210", enabled=True) if is_mcc else None,
        )
        with mock.patch(f"{_GOOGLE_ADS_MODULE}.google_ads_client", return_value=client):
            GoogleAdsSource().validate_credentials(config, team_id=1, api_version=pin)

        client.get_service.assert_called_once_with(service_name, version=expected)


class TestDiscoveryVersionThreading:
    _SCHEMAS_PATH = "products.warehouse_sources.sources.google_ads.google_ads.get_schemas"

    @pytest.mark.parametrize("pin, expected", [("v23", "v23"), ("v24", "v24"), ("v25", "v25"), (None, "v25")])
    def test_get_schemas_discovers_against_resolved_pin(self, pin, expected):
        # Discovery must reconcile against the source's pinned version, not always the default —
        # a v23-pinned source must not discover schemas under the newer default (v25).
        config = GoogleAdsSourceConfig(customer_id="1234567890", google_ads_integration_id=1)
        with mock.patch(self._SCHEMAS_PATH, return_value={}) as mock_get_schemas:
            GoogleAdsSource().get_schemas(config, team_id=1, api_version=pin)

        mock_get_schemas.assert_called_once_with(config, 1, expected)


class TestTypeUrlVersionResolution:
    @pytest.mark.parametrize("api_version", ["v23", "v24", "v25"])
    def test_resolves_enum_type_url_against_matching_version(self, api_version):
        # Response type URLs carry the API version they were produced under, so the resolver must
        # decode a v23, v24 and v25 response each against its own protos.
        enum_cls = _resolve_protobuf_message_type_url(f"google.ads.googleads.{api_version}.enums.DeviceEnum")
        assert enum_cls.__module__.startswith(f"google.ads.googleads.{api_version}.")

    def test_unknown_version_raises(self):
        with pytest.raises(ValueError):
            _resolve_protobuf_message_type_url("google.ads.googleads.v99.enums.DeviceEnum")


class TestResourceSchemaInvariants:
    @pytest.mark.parametrize("alias", sorted(RESOURCE_SCHEMAS))
    def test_primary_key_columns_are_selected(self, alias):
        # Rows are built only from the fields in the SELECT clause, so a primary key naming a field
        # the table doesn't select produces rows without that column. The Delta merge then either
        # fails on the missing key or matches every row, seeding duplicates on every sync.
        contents = RESOURCE_SCHEMAS[alias]
        assert set(contents["primary_key"]) <= set(contents["field_names"])

    @pytest.mark.parametrize("alias", sorted(RESOURCE_SCHEMAS))
    def test_partition_keys_are_selected(self, alias):
        # Partition keys are read off the synced rows, so an unselected partition key would leave the
        # pipeline partitioning on a column that never arrives.
        contents = RESOURCE_SCHEMAS[alias]
        assert set(contents.get("partition_keys") or []) <= set(contents["field_names"])

    @pytest.mark.parametrize("alias", sorted(RESOURCE_SCHEMAS))
    def test_incremental_tables_filter_on_a_selected_segments_date(self, alias):
        # `requires_filter` tables are queried with a `segments.date` window and partitioned on
        # `segments_date`. Declaring a different filter field, or not selecting segments.date, breaks
        # both the incremental window and the partitioning. `change_event` is read by its own
        # `ChangeEventReader` on `change_event.change_date_time` and is not partitioned.
        contents = RESOURCE_SCHEMAS[alias]
        if "filter_field_names" not in contents or alias == "change_event":
            return
        assert contents["filter_field_names"] == [("segments.date", IncrementalFieldType.Date)]
        assert "segments.date" in contents["field_names"]

    @pytest.mark.parametrize("alias", sorted(RESOURCE_SCHEMAS))
    def test_top_impression_metrics_use_a_compatible_resource_and_segments(self, alias):
        # Google rejects the whole query when these metrics meet a resource or segment outside their
        # "Selectable with" list, so every sync of the table fails.
        contents = RESOURCE_SCHEMAS[alias]
        if not _TOP_IMPRESSION_METRICS & set(contents["field_names"]):
            return
        assert contents["resource_name"] in _TOP_IMPRESSION_SELECTABLE_RESOURCES
        segments = {field for field in contents["field_names"] if field.startswith("segments.")}
        assert segments <= _TOP_IMPRESSION_SELECTABLE_SEGMENTS


_TOP_IMPRESSION_METRICS = {"metrics.top_impression_percentage", "metrics.absolute_top_impression_percentage"}

# The "Selectable with" list that both metrics share in the Google Ads API v25 metrics reference:
# https://developers.google.com/google-ads/api/fields/v25/metrics#metrics.top_impression_percentage
_TOP_IMPRESSION_SELECTABLE_RESOURCES = {
    "ad_group",
    "ad_group_ad",
    "ad_group_asset",
    "ad_group_audience_view",
    "asset_set_asset",
    "campaign",
    "campaign_asset",
    "campaign_audience_view",
    "campaign_search_term_view",
    "customer",
    "customer_asset",
    "geographic_view",
    "keyword_view",
    "location_interest_view",
    "search_term_view",
    "targeting_expansion_view",
    "webpage_view",
}
_TOP_IMPRESSION_SELECTABLE_SEGMENTS = {
    "segments.ad_network_type",
    "segments.ad_sub_network_type",
    "segments.asset_interaction_target.asset",
    "segments.asset_interaction_target.interaction_on_this_asset",
    "segments.date",
    "segments.day_of_week",
    "segments.device",
    "segments.geo_target_city",
    "segments.geo_target_country",
    "segments.geo_target_metro",
    "segments.geo_target_region",
    "segments.hour",
    "segments.keyword.ad_group_criterion",
    "segments.keyword.info.match_type",
    "segments.keyword.info.text",
    "segments.match_type",
    "segments.month",
    "segments.quarter",
    "segments.search_term_match_source",
    "segments.search_term_match_type",
    "segments.search_term_targeting_status",
    "segments.week",
    "segments.year",
}


class TestConversionActionSegmentedStats:
    @pytest.mark.parametrize(
        "alias",
        [
            "campaign_conversion_action_stats",
            "ad_group_conversion_action_stats",
            "keyword_conversion_action_stats",
        ],
    )
    def test_only_conversion_metrics_are_selected(self, alias):
        # Google rejects a query that pairs segments.conversion_action with a non-conversion metric,
        # which would fail the whole table rather than drop a column. Keep the metric list to the
        # conversion family.
        field_names = RESOURCE_SCHEMAS[alias]["field_names"]
        metrics = [f for f in field_names if f.startswith("metrics.")]

        assert metrics
        assert all("conversion" in metric for metric in metrics)


class TestCriterionTablesReachNegatives:
    # The keyword table is backed by keyword_view, which only ever returns positive, servable
    # keywords. These criterion tables are the only way to reach negative keywords and other
    # exclusions, and that reachability hinges on selecting the `negative` flag — without it the row
    # can't be told apart from a positive target, defeating the table's reason to exist.
    @pytest.mark.parametrize(
        "alias, negative_field",
        [
            ("ad_group_criterion", "ad_group_criterion.negative"),
            ("campaign_criterion", "campaign_criterion.negative"),
        ],
    )
    def test_negative_flag_is_selected(self, alias, negative_field):
        assert negative_field in RESOURCE_SCHEMAS[alias]["field_names"]


class TestBreakdownStatsDefaultOff:
    # These tables fan a day of spend out across placements, product groups, hours and
    # demographics, so they are orders of magnitude larger than the campaign and ad group reports.
    # Keep them opt-in so new connections do not start these large imports without a table selection.
    @pytest.mark.parametrize(
        "alias",
        [
            "age_range_stats",
            "campaign_conversion_action_stats",
            "ad_group_conversion_action_stats",
            "keyword_conversion_action_stats",
            "campaign_hourly_stats",
            "detail_placement_stats",
            "gender_stats",
            "location_stats",
            "product_group_stats",
            "user_location_stats",
            "ad_group_criterion",
            "campaign_criterion",
        ],
    )
    def test_breakdown_stats_are_opt_in_and_described(self, alias):
        contents = RESOURCE_SCHEMAS[alias]

        assert contents["should_sync_default"] is False
        assert contents["description"]


@pytest.mark.parametrize("alias", ["keyword", "keyword_stats", "landing_page_stats"])
def test_search_performance_tables_are_preselected(alias: str) -> None:
    assert RESOURCE_SCHEMAS[alias].get("should_sync_default", True) is True


class TestGrpcKeepalive:
    def test_channel_options_enable_keepalive_once(self):
        from google.ads.googleads import client as google_ads_client_module

        from products.warehouse_sources.sources.google_ads.google_ads import _ensure_grpc_receive_limit

        _ensure_grpc_receive_limit()
        _ensure_grpc_receive_limit()

        keys = [key for key, _ in google_ads_client_module._GRPC_CHANNEL_OPTIONS]
        options = dict(google_ads_client_module._GRPC_CHANNEL_OPTIONS)
        for key in ("grpc.keepalive_time_ms", "grpc.keepalive_timeout_ms", "grpc.keepalive_permit_without_calls"):
            assert keys.count(key) == 1
        assert options["grpc.keepalive_time_ms"] > options["grpc.keepalive_timeout_ms"] > 0


class TestCallDeadline:
    @pytest.mark.parametrize(
        "error, expected",
        [
            (google_api_exceptions.DeadlineExceeded("504 Deadline Exceeded"), True),
            (_StatusCodeRpcError(grpc.StatusCode.DEADLINE_EXCEEDED), True),
            (_google_ads_exception_wrapping(_StatusCodeRpcError(grpc.StatusCode.DEADLINE_EXCEEDED)), True),
            (_grpc_unavailable_error(), False),
            (google_api_exceptions.ServiceUnavailable("502:Bad Gateway"), False),
            (ValueError("boom"), False),
        ],
    )
    def test_is_deadline_exceeded_error(self, error, expected):
        assert _is_deadline_exceeded_error(error) is expected

    @pytest.mark.parametrize(
        "error",
        [
            google_api_exceptions.DeadlineExceeded("504 Deadline Exceeded"),
            _google_ads_exception_wrapping(_StatusCodeRpcError(grpc.StatusCode.DEADLINE_EXCEEDED)),
        ],
    )
    def test_deadline_is_raised_without_in_process_retry(self, error):
        service = _FlakyService(_single_page(), error=error, fail_times=10)
        manager = _FakeResumableManager(saved_token=None)

        with mock.patch("products.warehouse_sources.sources.google_ads.google_ads.time.sleep") as sleep:
            with pytest.raises(GoogleAdsCallDeadlineExceeded):
                list(
                    _search_as_arrow_tables(
                        service=service,  # type: ignore[arg-type]
                        customer_id="1234567890",
                        query="SELECT campaign.name FROM campaign",
                        table=_single_row_table(),
                        resumable_source_manager=manager,  # type: ignore[arg-type]
                    )
                )

        assert service.calls == 1
        sleep.assert_not_called()

    def test_every_search_call_carries_the_deadline(self):
        timeouts: list[float | None] = []

        class _Recorder:
            def search(self, request: dict, timeout: float | None = None):
                timeouts.append(timeout)
                return SimpleNamespace(pages=iter([_single_page()]))

        list(
            _search_as_arrow_tables(
                service=_Recorder(),  # type: ignore[arg-type]
                customer_id="1234567890",
                query="SELECT campaign.name FROM campaign",
                table=_single_row_table(),
                resumable_source_manager=_FakeResumableManager(saved_token=None),  # type: ignore[arg-type]
            )
        )

        assert timeouts == [GOOGLE_ADS_CALL_TIMEOUT_SECONDS]


class _ShardedManager:
    def __init__(self, saved: GoogleAdsResumeConfig | None = None):
        self._saved = saved
        self.saved_states: list[tuple[str, str | None]] = []

    def can_resume(self) -> bool:
        return self._saved is not None

    def load_state(self) -> GoogleAdsResumeConfig | None:
        return self._saved

    def save_state(self, data: GoogleAdsResumeConfig) -> None:
        self.saved_states.append((data.page_token, data.campaign_id))


class _ShardedService:
    """Serves a campaign id list, then one one-row page per campaign-filtered query."""

    def __init__(self, campaign_ids: list[str]):
        self.campaign_ids = campaign_ids
        self.queries: list[tuple[str, str]] = []

    def search(self, request: dict, timeout: float | None = None):
        query = request["query"]
        self.queries.append((query, request["page_token"]))
        if query.startswith("SELECT campaign.id FROM campaign"):
            results = [SimpleNamespace(campaign=SimpleNamespace(id=int(i))) for i in self.campaign_ids]
            page = SimpleNamespace(results=results, next_page_token="")
        else:
            campaign_id = query.rsplit("campaign.id = ", 1)[1]
            page = SimpleNamespace(
                field_mask=SimpleNamespace(paths=["campaign.name"]),
                results=[SimpleNamespace(campaign=SimpleNamespace(name=f"c{campaign_id}"))],
                next_page_token="",
            )
        return SimpleNamespace(pages=iter([page]))


class TestCampaignShardedSearch:
    def _compose(self, lower, upper, extra=None) -> str:
        return (
            f"SELECT campaign.name FROM keyword_view WHERE {extra}"
            if extra
            else "SELECT campaign.name FROM keyword_view"
        )

    def _run(self, service: _ShardedService, manager: _ShardedManager) -> list[str]:
        tables = _search_by_campaign(
            service,  # type: ignore[arg-type]
            "1234567890",
            self._compose,
            _single_row_table(),
            manager,  # type: ignore[arg-type]
        )
        return [row["campaign_name"] for t in tables for row in t.to_pylist()]

    @pytest.mark.parametrize(
        "saved, expected_names",
        [
            (None, ["c1", "c2", "c3"]),
            (GoogleAdsResumeConfig(page_token="", campaign_id="2"), ["c2", "c3"]),
            (GoogleAdsResumeConfig(page_token="", campaign_id="3"), ["c3"]),
            # State from before sharding, or naming a deleted campaign, restarts the whole resource.
            (GoogleAdsResumeConfig(page_token="TOKEN"), ["c1", "c2", "c3"]),
            (GoogleAdsResumeConfig(page_token="TOKEN", campaign_id="99"), ["c1", "c2", "c3"]),
        ],
    )
    def test_resumes_at_saved_campaign(self, saved, expected_names):
        service = _ShardedService(["1", "2", "3"])

        assert self._run(service, _ShardedManager(saved)) == expected_names

    def test_checkpoints_next_campaign_and_filters_each_query(self):
        service = _ShardedService(["1", "2", "3"])
        manager = _ShardedManager()

        self._run(service, manager)

        assert manager.saved_states == [("", "2"), ("", "3")]
        shard_queries = [q for q, _ in service.queries if "keyword_view" in q]
        assert shard_queries == [self._compose(None, None, f"campaign.id = {i}") for i in (1, 2, 3)]

    def test_saved_page_token_is_only_sent_for_its_own_campaign(self):
        service = _ShardedService(["1", "2"])
        manager = _ShardedManager(GoogleAdsResumeConfig(page_token="TOKEN", campaign_id="1"))

        self._run(service, manager)

        shard_calls = [(q.rsplit("= ", 1)[1], token) for q, token in service.queries if "keyword_view" in q]
        assert shard_calls == [("1", "TOKEN"), ("2", "")]

    def test_no_campaigns_yields_nothing(self):
        assert self._run(_ShardedService([]), _ShardedManager()) == []
