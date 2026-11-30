import pytest

import requests

from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    error_message_matches,
)
from products.warehouse_sources.sources.shopify._config import ShopifyAuthMethodConfig, ShopifySourceConfig
from products.warehouse_sources.sources.shopify.source import ShopifySource


def _http_error_message(status_code: int, reason: str) -> str:
    # Build the exact string requests.raise_for_status produces, so the test breaks if
    # the match substring ever drifts from the real message format.
    response = requests.models.Response()
    response.status_code = status_code
    response.reason = reason
    response.url = "https://msivuk-gs.myshopify.com/admin/api/2025-10/graphql.json"
    with pytest.raises(requests.HTTPError) as exc_info:
        response.raise_for_status()
    return str(exc_info.value)


@pytest.mark.parametrize(
    "error_message",
    [
        "Shopify GraphQL error: Access denied for fulfillmentOrders field.",
        "Shopify GraphQL error: Access denied for markets field.",
    ],
)
def test_graphql_access_denied_is_non_retryable(error_message):
    patterns = ShopifySource().get_non_retryable_errors()
    assert any(pattern in error_message for pattern in patterns), (
        f"GraphQL access-denied error '{error_message}' should match a non-retryable pattern"
    )


@pytest.mark.parametrize(
    "graphql_errors,expected_message",
    [
        (
            ["Access denied for products field. Required access: `read_products` access scope."],
            "Your Shopify access token is missing the read_products access scope this table needs. "
            "Add it to your Shopify app, update the app on your store and any pasted access token in the source, "
            "then re-enable the sync.",
        ),
        (
            [
                "Access denied for products field. Required access: `read_products` access scope.",
                "Access denied for resourcePublications field. Required access: `read_publications` access scope.",
            ],
            "Your Shopify access token is missing the read_products, read_publications access scopes this "
            "table needs. Add them to your Shopify app, update the app on your store and any pasted access token in "
            "the source, then re-enable the sync.",
        ),
        (
            ["Access denied for products field."],
            "Your Shopify access token is missing an access scope this table needs. Add the missing scope "
            "to your Shopify app, update the app on your store and any pasted access token in the source, "
            "then re-enable the sync.",
        ),
        (
            ["Access denied for products field.", "Field 'legacyResourceId' doesn't exist on type 'Product'"],
            "Your Shopify access token is missing an access scope this table needs. Add the missing scope "
            "to your Shopify app, update the app on your store and any pasted access token in the source, "
            "then re-enable the sync.",
        ),
    ],
)
def test_sync_access_denied_names_the_scope_shopify_reports(graphql_errors, expected_message):
    def script(request: RecordedRequest) -> ScriptedResponse:
        return ScriptedResponse(json={"errors": [{"message": message} for message in graphql_errors]})

    config = ShopifySourceConfig(
        shopify_store_id="my-store",
        auth_method=ShopifyAuthMethodConfig(selection="access_token", shopify_access_token="shpat_test"),
    )
    result = SourceDriver(ShopifySource(), config).run("products", script)

    assert result.raised is not None
    raised = str(result.raised)
    non_retryable_errors = ShopifySource().get_non_retryable_errors()
    assert error_message_matches(raised, non_retryable_errors.keys())
    # The pipeline shows the first matching non-None message, else the raised message itself.
    mapped = [message for pattern, message in non_retryable_errors.items() if message and pattern in raised]
    customer_message = mapped[0] if mapped else raised
    assert customer_message == expected_message


@pytest.mark.parametrize(
    "error_message",
    [
        "Shopify GraphQL error: This app is not approved to access the Customer object. Access to "
        "personally identifiable information (PII) like customer names, addresses, emails, phone "
        "numbers is only available on Shopify, Advanced, and Plus plans. Learn more: "
        "https://admin.shopify.com/store/example-store/settings/apps/development/123456789/configuration",
        "Shopify GraphQL error: This app is not approved to access the Order object. Access to "
        "personally identifiable information (PII) like customer names, addresses, emails, phone "
        "numbers is only available on Shopify, Advanced, and Plus plans. Learn more: "
        "https://admin.shopify.com/store/example-store/settings/apps/development/123456789/configuration",
    ],
)
def test_graphql_pii_plan_restricted_is_non_retryable(error_message):
    patterns = ShopifySource().get_non_retryable_errors()
    assert any(pattern in error_message for pattern in patterns), (
        f"GraphQL PII-plan-restricted error '{error_message}' should match a non-retryable pattern"
    )


@pytest.mark.parametrize(
    "error_message",
    [
        "Shopify GraphQL error: Throttled",
        "Shopify: internal error from request 500 Internal Server Error",
        "Unexpected graphql response format in Shopify rows read. Keys: ['extensions']",
    ],
)
def test_transient_graphql_errors_stay_retryable(error_message):
    patterns = ShopifySource().get_non_retryable_errors()
    assert not any(pattern in error_message for pattern in patterns), (
        f"transient error '{error_message}' should remain retryable"
    )


@pytest.mark.parametrize(
    "status_code,reason",
    [
        (404, "Not Found"),
    ],
)
def test_admin_api_store_not_found_is_non_retryable(status_code, reason):
    # No live store answers at the configured address, so every retry re-reads the same 404 and
    # the raw message hands the user back their own store URL instead of the fix.
    error_message = _http_error_message(status_code, reason)
    patterns = ShopifySource().get_non_retryable_errors()
    assert any(pattern in error_message for pattern in patterns), (
        f"store-not-found error '{error_message}' should match a non-retryable pattern"
    )


@pytest.mark.parametrize(
    "status_code,reason",
    [
        (408, "Request Timeout"),
        (429, "Too Many Requests"),
        (500, "Internal Server Error"),
        (502, "Bad Gateway"),
        (503, "Service Unavailable"),
    ],
)
def test_transient_http_errors_stay_retryable(status_code, reason):
    error_message = _http_error_message(status_code, reason)
    patterns = ShopifySource().get_non_retryable_errors()
    assert not any(pattern in error_message for pattern in patterns), (
        f"transient error '{error_message}' should remain retryable"
    )


@pytest.mark.parametrize(
    "error_message",
    [
        "Shopify: rate limit exceeded...",
        "Shopify: internal error from request 500 Internal Server Error",
        'Shopify: internal errors in payload [{"message": "internal error", "extensions": {"code": "internal_server_error"}}]',
        "Shopify: connection broken while reading response: Connection broken: IncompleteRead(0 bytes read)",
        "Shopify: request timeout from request 408 Request Timeout",
        "Failed to retrieve Shopify access token: 500 Internal Server Error",
        "Failed to retrieve Shopify access token: 429 Too Many Requests",
    ],
)
def test_exhausted_internal_retries_are_classified_as_retryable(error_message):
    # These messages only reach `_handle_import_error` after `_make_paginated_shopify_request`'s
    # own tenacity retries (5 attempts) are exhausted, so they should be logged as a warning
    # and left for Temporal's activity retry rather than reported to error tracking as noise.
    patterns = ShopifySource().get_retryable_errors()
    assert any(pattern in error_message for pattern in patterns), (
        f"exhausted-retry error '{error_message}' should be classified as retryable"
    )
