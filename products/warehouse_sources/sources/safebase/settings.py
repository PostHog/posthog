from dataclasses import field
from typing import Any

from products.warehouse_sources.sources.sdk import frozen

SAFEBASE_BASE_URL = "https://app.safebase.io/api/ext/v1/rest"
ACCOUNTS_PAGE_SIZE = 100  # API maximum
ACCOUNTS_MAX_PAGES = 500  # the API rejects a higher pageNumber

AUTH_ERROR = (
    "SafeBase didn't accept this API key, or the key is missing the `accounts:view` scope. "
    "Create a key with that scope in SafeBase, then reconnect the source."
)


@frozen
class SafeBaseEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    params: dict[str, Any] = field(default_factory=dict)
    paginated: bool = False


SAFEBASE_ENDPOINTS: dict[str, SafeBaseEndpointConfig] = {
    "access_requests": SafeBaseEndpointConfig(
        name="access_requests",
        path="/requests",
        primary_keys=["id"],
    ),
    "accounts": SafeBaseEndpointConfig(
        name="accounts",
        path="/accounts",
        primary_keys=["id"],
        params={"pageSize": ACCOUNTS_PAGE_SIZE},
        paginated=True,
    ),
}

ENDPOINTS = tuple(SAFEBASE_ENDPOINTS)
