"""Credentials and clients for reaching a customer's S3 bucket, shared by every product that writes to one."""

import json
import typing
import asyncio
import secrets
import datetime as dt
import contextlib
import collections.abc
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from django.conf import settings

import aioboto3
import botocore.exceptions
from aiobotocore.config import AioConfig
from aiobotocore.credentials import AioRefreshableCredentials
from aiobotocore.httpsession import AIOHTTPSession
from aiobotocore.session import get_session

from posthog.credentials_service.callers import CredentialsCaller
from posthog.credentials_service.settings_fallback import get_or_settings
from posthog.security.pinned_aiohttp import PinnedTCPConnector
from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import (
    UNRESOLVED_HOST_REASON,
    ResolvedIPs,
    _dev_bypass_enabled,
    _test_bypass_enabled,
    canonicalize_host,
    validate_url_and_pin_ips,
)

if typing.TYPE_CHECKING:
    from types_aiobotocore_s3.client import S3Client


@dataclass(frozen=True)
class AWSCredentials:
    """An AWS key pair, optionally temporary.

    A stdlib dataclass rather than a pydantic one: this crosses the Temporal payload
    boundary on every S3 and Redshift export, and callers build it positionally, so it
    stays as plain a dataclass as the rest of the Temporal inputs in ``service.py``.
    The secret key and the session token stay out of ``repr``, so they cannot reach a
    log line. The access key id identifies the credential rather than authenticating
    it, so it stays visible for debugging.
    """

    aws_access_key_id: str
    aws_secret_access_key: str = field(repr=False)
    aws_session_token: str | None = field(default=None, repr=False)
    expiration: dt.datetime | None = field(default=None)

    @property
    def expiry_time(self) -> str | None:
        """ISO-8601 expiration time for temporary credentials, if available."""
        if self.expiration is None:
            return None
        return self.expiration.isoformat()


RefreshCoroutine = typing.Callable[[], typing.Awaitable[AWSCredentials]]


SESSION = aioboto3.Session()


class InvalidS3EndpointError(Exception):
    """Exception raised when an S3 endpoint is invalid."""

    def __init__(self, message: str = "Endpoint URL is invalid."):
        super().__init__(message)


class InvalidCredentialsError(Exception):
    """Exception raised when the S3 credentials are invalid."""

    def __init__(self, message: str = "Credentials are invalid."):
        super().__init__(message)


class ExternalRoleArnNotConfiguredError(Exception):
    """Raised when this environment has no role of ours to assume a customer's role with.

    Role-based AWS access always goes through our own external role first. Without it every
    attempt fails identically, regardless of how the customer's own role ARN is set up, so
    retrying never helps.
    """

    def __init__(self) -> None:
        super().__init__("Role-based AWS access is not available: BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN is not set.")


class PolicyStatement(typing.TypedDict):
    Effect: typing.Literal["Allow", "Deny"]
    Action: list[str]
    Resource: list[str] | str


async def get_credentials_using_user_aws_role(
    aws_role_arn: str,
    external_id: str,
    /,
    session_name: str,
    policy_statements: list[PolicyStatement],
    duration: int = 3600,
    max_attempts: int = 5,
    delay: int | float = 1.0,
    external_role_arn: str | None = None,
) -> AWSCredentials:
    """Attempt to obtain credentials assuming a user-provided AWS role.

    This assumes the pre-configured external AWS role available as the
    BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN setting is provided to users upon setting
    up an AWS S3 integration.

    Then, we use credentials from the external AWS role to assume the role
    provided by our users, finally returning our users credentials.

    Arguments:
        aws_role_arn: User-provided AWS role ARN. Should have S3 access
            permissions required for batch exports.
        external_id: An additional ID provided to users for security.
        session_name: The name used for both AWS sessions.
        policy_statements: Policy statements to request narrower permissions on
            final assumed role.
        duration: Maximum session duration, in seconds (1 hour limit).
        max_attempts: How many times to attempt to connect. Useful for tests as
            roles and/or policies may not be immediately available.
        delay: Initial delay in between connection attempts.
        external_role_arn: The external-access role to assume first. Another use case passes its own
            dedicated role here. Defaults to the batch exports role.
    """
    if external_role_arn is None:
        external_role_arn = await asyncio.to_thread(
            get_or_settings, "BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN", CredentialsCaller.BATCH_EXPORTS
        )
    if not external_role_arn:
        raise ExternalRoleArnNotConfiguredError()

    for attempt in range(1, max_attempts + 1):
        try:
            async with SESSION.client("sts") as sts:
                first_response = await sts.assume_role(
                    RoleArn=external_role_arn,
                    RoleSessionName=session_name,
                    # Hard limit of 1h imposed by AWS
                    # TODO: Support refreshable credentials so we can support batch
                    # exports running for longer
                    DurationSeconds=duration,
                    Policy=json.dumps(
                        # Narrow permissions to only allow assuming provided role with this
                        # session.
                        {
                            "Version": "2012-10-17",
                            "Statement": [
                                {
                                    "Effect": "Allow",
                                    "Action": ["sts:AssumeRole"],
                                    "Resource": aws_role_arn,
                                },
                            ],
                        }
                    ),
                )

        except botocore.exceptions.ClientError as e:
            code = e.response["Error"]["Code"]
            if code not in ("AccessDenied", "InvalidClientTokenId") or attempt == max_attempts:
                raise

            await asyncio.sleep(min(delay * (2**attempt), 32))
            continue

        external_session = aioboto3.Session(
            aws_access_key_id=first_response["Credentials"]["AccessKeyId"],
            aws_secret_access_key=first_response["Credentials"]["SecretAccessKey"],
            aws_session_token=first_response["Credentials"]["SessionToken"],
        )
        try:
            async with external_session.client("sts") as sts:
                try:
                    # This first call is expected to fail, as it includes an
                    # invalid ExternalId. Passing here would indicate the
                    # customer has not included ExternalId condition in their
                    # policy, and we should fail.
                    _ = await sts.assume_role(
                        RoleArn=aws_role_arn,
                        RoleSessionName=session_name,
                        DurationSeconds=duration,
                        ExternalId=secrets.token_hex(67),
                    )
                except Exception:
                    pass
                else:
                    raise InvalidCredentialsError(
                        f"The provided role '{aws_role_arn}' allows access without a required external id condition. Update the role's policy with a condition to match '{external_id}' as a external id."
                    )
                second_response = await sts.assume_role(
                    RoleArn=aws_role_arn,
                    RoleSessionName=session_name,
                    DurationSeconds=duration,
                    ExternalId=external_id,
                    Policy=json.dumps(
                        # Narrow permissions in this session.
                        {
                            "Version": "2012-10-17",
                            "Statement": policy_statements,
                        }
                    ),
                )

        except botocore.exceptions.ClientError as e:
            code = e.response["Error"]["Code"]
            if code not in ("AccessDenied", "InvalidClientTokenId") or attempt == max_attempts:
                raise

            await asyncio.sleep(min(delay * (2**attempt), 32))
            continue
        else:
            break

    return AWSCredentials(
        aws_access_key_id=second_response["Credentials"]["AccessKeyId"],
        aws_secret_access_key=second_response["Credentials"]["SecretAccessKey"],
        aws_session_token=second_response["Credentials"]["SessionToken"],
        expiration=second_response["Credentials"]["Expiration"],
    )


def make_refresh_credentials_as_metadata(
    refresh_using: RefreshCoroutine,
) -> typing.Callable[[], typing.Awaitable[dict[str, str]]]:
    async def _refresh():
        creds = await refresh_using()

        assert creds.aws_session_token
        assert creds.expiry_time

        return {
            "access_key": creds.aws_access_key_id,
            "secret_key": creds.aws_secret_access_key,
            "token": creds.aws_session_token,
            "expiry_time": creds.expiry_time,
        }

    return _refresh


def get_refreshable_session(credentials: AWSCredentials, refresh_using: RefreshCoroutine) -> aioboto3.Session:
    wrapped = make_refresh_credentials_as_metadata(refresh_using)

    assert credentials.aws_session_token
    assert credentials.expiration

    refreshable_credentials = AioRefreshableCredentials(
        access_key=credentials.aws_access_key_id,
        secret_key=credentials.aws_secret_access_key,
        token=credentials.aws_session_token,
        expiry_time=credentials.expiration,
        refresh_using=wrapped,
        method="sts-assume-role",
    )

    botocore_session = get_session()
    botocore_session._credentials = refreshable_credentials  # type: ignore[attr-defined]

    return aioboto3.Session(botocore_session=botocore_session)


class PinnedS3HTTPSession(AIOHTTPSession):
    def __init__(self, **kwargs: typing.Any) -> None:
        super().__init__(**kwargs)
        self._host_to_resolved_ips: dict[str, ResolvedIPs] = {}
        self._hosts_to_refresh: set[str] = set()
        self._pin_lock = asyncio.Lock()

    def _create_connector(self, proxy_url: str | None) -> PinnedTCPConnector:
        """Replace aioboto3's connector with our own."""
        connector = super()._create_connector(proxy_url)  # type: ignore[misc]
        self._exit_stack.push_async_callback(connector.close)  # type: ignore[attr-defined]

        return PinnedTCPConnector(
            self._host_to_resolved_ips,
            limit=connector.limit,
            ssl=connector._ssl,
            **self._connector_args,  # type: ignore[attr-defined]
        )

    async def _pin_host(self, host: str, origin: str) -> None:
        if host in self._host_to_resolved_ips and host not in self._hosts_to_refresh:
            return

        async with self._pin_lock:
            # Another request may have populated or refreshed the pins while we waited.
            if host in self._host_to_resolved_ips and host not in self._hosts_to_refresh:
                return

            verdict = await asyncio.to_thread(validate_url_and_pin_ips, origin)

            if verdict.reason == UNRESOLVED_HOST_REASON:
                # Raise this to allow the SDK to retry.
                raise botocore.exceptions.EndpointConnectionError(endpoint_url=origin)

            if not verdict.allowed or not verdict.pinned_ips:
                raise InvalidS3EndpointError()

            self._host_to_resolved_ips[host] = verdict.pinned_ips
            self._hosts_to_refresh.discard(host)

    async def send(self, request):
        """Validate IPs before sending the request."""
        url = urlsplit(request.url)
        host = url.hostname

        if host is None:
            raise InvalidS3EndpointError()

        host = canonicalize_host(host)
        origin = url._replace(path="", query="", fragment="").geturl()
        await self._pin_host(host, origin)
        pinned_ips = self._host_to_resolved_ips[host]

        try:
            return await super().send(request)
        except (
            botocore.exceptions.EndpointConnectionError,
            botocore.exceptions.ConnectTimeoutError,
            botocore.exceptions.ReadTimeoutError,
            botocore.exceptions.ConnectionClosedError,
        ):
            if self._proxy_config.proxy_url_for(request.url):  # type: ignore[attr-defined]
                raise
            # A delayed failure must not invalidate pins refreshed by another request.
            if self._host_to_resolved_ips[host] is pinned_ips:
                # IMPORTANT: Do not clear validated ips as an empty dict permits normal DNS
                self._hosts_to_refresh.add(host)
            raise
        except botocore.exceptions.HTTPClientError as err:
            if isinstance(err.kwargs.get("error"), SSRFBlockedError):
                raise InvalidS3EndpointError(str(err.kwargs["error"])) from err
            raise


@contextlib.asynccontextmanager
async def s3_client(
    aws_credentials: AWSCredentials,
    region: str | None,
    use_virtual_style_addressing: bool = False,
    endpoint_url: str | None = None,
    refresh_using: RefreshCoroutine | None = None,
) -> collections.abc.AsyncIterator["S3Client"]:
    if refresh_using is not None:
        session = get_refreshable_session(aws_credentials, refresh_using)
    else:
        session = aioboto3.Session(
            aws_access_key_id=aws_credentials.aws_access_key_id,
            aws_secret_access_key=aws_credentials.aws_secret_access_key,
            aws_session_token=aws_credentials.aws_session_token,
        )

    config: dict[str, typing.Any] = {
        # Increase connection pool, so to ensure we're not limited by this
        "max_pool_connections": settings.BATCH_EXPORT_S3_MAX_CONCURRENT_UPLOADS * 5,
        # Set checksum calculation to 'when_required' for compatibility with S3-compatible
        # services like GCS that don't support AWS's newer checksum features
        "request_checksum_calculation": "when_required",
        "response_checksum_validation": "when_required",
    }
    if use_virtual_style_addressing:
        config["s3"] = {"addressing_style": "virtual"}

    if endpoint_url is not None and not (_dev_bypass_enabled() or _test_bypass_enabled()):
        config["http_session_cls"] = PinnedS3HTTPSession

    try:
        async with session.client(
            "s3", config=AioConfig(**config), region_name=region, endpoint_url=endpoint_url
        ) as s3_client:
            yield s3_client

    except ValueError as err:
        if "Invalid endpoint" in str(err):
            raise InvalidS3EndpointError(str(err)) from err
        raise
    except botocore.exceptions.EndpointResolutionError as err:
        raise InvalidS3EndpointError from err
