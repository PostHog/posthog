import base64
import logging
from typing import Any, Literal, Optional

import requests

from posthog.egress.customerio import customerio_request

logger = logging.getLogger(__name__)

REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class CustomerIOAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        # The HTTP status Customer.io returned, or None when the request got no response.
        self.status_code = status_code


class CustomerIOClient:
    """Client for interacting with Customer.io App API"""

    US_BASE_URL = "https://api.customer.io/v1"
    EU_BASE_URL = "https://beta-api-eu.customer.io/v1"

    def __init__(self, app_api_key: str, region: str = "us", timeout: int = 30) -> None:
        self.api_key = app_api_key
        self.timeout = timeout
        self.region: Literal["us", "eu"] = "eu" if region.lower() == "eu" else "us"
        self.BASE_URL = self.EU_BASE_URL if self.region == "eu" else self.US_BASE_URL
        self.session = requests.Session()
        # Don't store credentials in session headers - add them per request instead
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    def _make_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[dict[str, Any]] = None,
        json_data: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Make an API request to Customer.io"""
        url = f"{self.BASE_URL}{endpoint}"

        try:
            # Add Authorization header per request instead of storing in session
            headers = {"Authorization": f"Bearer {self.api_key}"}
            response = self.session.request(
                method=method,
                url=url,
                params=params,
                json=json_data,
                headers=headers,
                timeout=self.timeout,
                # Customer.io redirects a key to its own region. The key only goes to the hosts above.
                allow_redirects=False,
            )
            if response.status_code in REDIRECT_STATUSES:
                raise CustomerIOAPIError("Customer.io sent a redirect.", status_code=response.status_code)
            response.raise_for_status()
            if response.status_code == 204:
                return {}
            return response.json()
        except requests.exceptions.HTTPError as e:
            error_msg = f"Customer.io API error: {e}"
            if hasattr(e, "response") and e.response:
                # Do NOT log response text to avoid leaking sensitive information
                status_info = f"Status: {e.response.status_code}"
                logger.exception(f"API request failed. {error_msg}. {status_info}")
            else:
                logger.exception(f"API request failed. {error_msg}")
            raise CustomerIOAPIError(error_msg, status_code=e.response.status_code if e.response is not None else None)
        except requests.exceptions.RequestException as e:
            raise CustomerIOAPIError(f"Request failed: {e}")

    def get(self, endpoint: str) -> dict[str, Any]:
        return self._make_request("GET", endpoint)

    def post(self, endpoint: str, json_data: dict[str, Any]) -> dict[str, Any]:
        """Only for calls that read, such as a search or an export. The import never changes the workspace."""
        return self._make_request("POST", endpoint, json_data=json_data)

    def get_subscription_topics(self) -> list[dict[str, Any]]:
        # Note: Customer.io uses 'subscription_topics' endpoint
        response = self._make_request("GET", "/subscription_topics")
        # The response contains topics in a 'topics' field
        return response.get("topics") or []

    def search_customers(
        self, filter_conditions: dict[str, Any], limit: int = 1000, start: Optional[str] = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": min(limit, 1000)}
        if start:
            params["start"] = start

        json_data = {"filter": filter_conditions}

        result = self._make_request("POST", "/customers", params=params, json_data=json_data)
        return result

    def get_globally_unsubscribed_customers(self, limit: int = 1000, start: Optional[str] = None) -> dict[str, Any]:
        # Customer.io also treats 1 as unsubscribed, but a search for true doesn't find it.
        filter_conditions = {
            "or": [{"attribute": {"field": "unsubscribed", "operator": "eq", "value": value}} for value in (True, "1")]
        }
        return self.search_customers(filter_conditions, limit, start)

    def get_suppressions(self, suppression_type: str, limit: int = 1000, offset: int = 0) -> list[dict[str, Any]]:
        """One page of the addresses Customer.io's email provider suppressed for `suppression_type`: `bounces`,
        `blocks`, `spam_reports` or `invalid_emails`. Each entry has `email`, `created`, `reason` and `status`."""
        response = self._make_request(
            "GET", f"/esp/suppression/{suppression_type}", params={"limit": min(limit, 1000), "offset": offset}
        )
        suppressions = response.get("suppressions")
        return suppressions if isinstance(suppressions, list) else []

    def get_transactional_messages(self) -> list[dict[str, Any]]:
        """Every transactional message in the workspace, without its content. The endpoint has no pages."""
        messages = self._make_request("GET", "/transactional").get("messages")
        return [message for message in messages if isinstance(message, dict)] if isinstance(messages, list) else []

    def get_transactional_contents(self, transactional_id: int | str) -> list[dict[str, Any]]:
        """One transactional message's content, one object per language. The default language has an empty
        `language`."""
        contents = self._make_request("GET", f"/transactional/{transactional_id}/contents").get("contents")
        return [content for content in contents if isinstance(content, dict)] if isinstance(contents, list) else []

    def get_customers_with_devices(self, ids: list[str], id_type: Literal["id", "email"]) -> list[dict[str, Any]]:
        """The attributes and devices of up to 100 people, in no particular order. Each person has `identifiers`
        with `id`, `email` and `cio_id`. A person Customer.io doesn't have is left out.

        Raises `CustomerIOEgressBudgetExhausted` when the key's shared budget sheds the call."""
        try:
            response = customerio_request(
                "POST",
                "/customers/attributes",
                api_key=self.api_key,
                region=self.region,
                source="messaging_provider_import",
                timeout=self.timeout,
                params={"id_type": id_type},
                json={"ids": ids},
            )
        except requests.exceptions.RequestException as e:
            raise CustomerIOAPIError(f"Request failed: {type(e).__name__}")
        if response.status_code in REDIRECT_STATUSES:
            raise CustomerIOAPIError("Customer.io sent a redirect.", status_code=response.status_code)
        if not response.ok:
            raise CustomerIOAPIError(f"Customer.io API error: {response.status_code}", status_code=response.status_code)
        try:
            customers = response.json().get("customers")
        except (ValueError, AttributeError):
            raise CustomerIOAPIError(
                "Customer.io sent a response PostHog can't read.", status_code=response.status_code
            )
        return [customer for customer in customers if isinstance(customer, dict)] if isinstance(customers, list) else []

    def validate_credentials(self) -> bool:
        try:
            # Try a simple API call to validate credentials
            # Using subscription_topics to check authentication
            self._make_request("GET", "/subscription_topics")
            return True
        except CustomerIOAPIError as e:
            logger.exception(f"Credential validation failed: {e}")
            # Try to provide more helpful error message
            if "401" in str(e):
                logger.exception(
                    "Authentication failed - please ensure you're using an App API key from Customer.io Settings > API Credentials > App API Keys"
                )
            elif "403" in str(e):
                logger.exception("Authorization failed - the API key may not have the required permissions")
            return False


class CustomerIOTrackClient:
    """Client for Customer.io Track API v2 — used to push preference changes back to Customer.io."""

    US_TRACK_URL = "https://track.customer.io"
    EU_TRACK_URL = "https://track-eu.customer.io"

    def __init__(self, site_id: str, api_key: str, region: str = "us", timeout: int = 30):
        self.site_id = site_id
        self.api_key = api_key
        self.timeout = timeout
        base = self.EU_TRACK_URL if region.lower() == "eu" else self.US_TRACK_URL
        self.entity_url = f"{base}/api/v2/entity"
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    def _auth_header(self) -> dict[str, str]:
        token = base64.b64encode(f"{self.site_id}:{self.api_key}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    def _identify(self, email: str, attributes: dict[str, Any]) -> None:
        payload: dict[str, Any] = {
            "type": "person",
            "identifiers": {"email": email},
            "action": "identify",
            "attributes": attributes,
        }
        try:
            resp = self.session.post(
                self.entity_url,
                json=payload,
                headers=self._auth_header(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            status_info = f"Status: {e.response.status_code}" if e.response is not None else ""
            logger.exception(f"Customer.io Track API error: {e}. {status_info}")
            raise CustomerIOAPIError(f"Track API error: {e}")
        except requests.exceptions.RequestException as e:
            raise CustomerIOAPIError(f"Track API request failed: {e}")

    def update_subscription_preferences(self, email: str, topic_prefs: dict[str, bool]) -> None:
        """Update per-topic subscription preferences using dot-notation (preserves other topics)."""
        if not topic_prefs:
            return
        attributes: dict[str, Any] = {
            f"cio_subscription_preferences.topics.{topic_key}": subscribed
            for topic_key, subscribed in topic_prefs.items()
        }
        self._identify(email, attributes)

    def set_global_unsubscribe(self, email: str, unsubscribed: bool) -> None:
        self._identify(email, {"unsubscribed": unsubscribed})
