from collections.abc import Awaitable, Callable

import requests
from google.api_core.exceptions import Forbidden, GoogleAPICallError, GoogleAPIError, NotFound
from google.auth.exceptions import GoogleAuthError

from ...core.blocking import run_blocking
from ...facade.destinations.bigquery import (
    BigQueryBillingNotEnabled,
    BigQueryError,
    BigQueryForbidden,
    BigQueryImpersonationDenied,
    BigQueryNotFound,
    BigQueryPermissionDenied,
)


def has_reason(err: GoogleAPICallError, reason: str) -> bool:
    # Job.result() puts BigQuery's errorResult in errors; an RPC can instead return an ErrorInfo.
    return err.reason == reason or any(isinstance(item, dict) and item.get("reason") == reason for item in err.errors)


def is_quota_exceeded(err: Forbidden) -> bool:
    return has_reason(err, "quotaExceeded") or "reason: quotaExceeded" in str(err)


def is_impersonation_denied(err: Exception) -> bool:
    # A token grant refusal arrives as a RefreshError over REST and as a 503 from the gRPC auth plugin.
    message = str(err)
    return "iam.serviceAccounts.getAccessToken" in message and "denied" in message


async def await_client_call[T](call: Awaitable[T]) -> T:
    try:
        return await call
    except NotFound as err:
        raise BigQueryNotFound(str(err)) from err
    except (GoogleAPIError, GoogleAuthError, requests.exceptions.RequestException, ConnectionError) as err:
        message = str(err)
        if is_impersonation_denied(err):
            raise BigQueryImpersonationDenied(message) from err
        if isinstance(err, Forbidden):
            if has_reason(err, "billingNotEnabled") or "reason: billingNotEnabled" in message:
                raise BigQueryBillingNotEnabled(message) from err
            if not is_quota_exceeded(err) and (
                has_reason(err, "accessDenied") or ("does not have" in message and "permission" in message)
            ):
                raise BigQueryPermissionDenied(message) from err
            raise BigQueryForbidden(message) from err
        raise BigQueryError(message) from err


def call_sdk[**P, T](func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Awaitable[T]:
    return await_client_call(run_blocking(func, *args, **kwargs))
