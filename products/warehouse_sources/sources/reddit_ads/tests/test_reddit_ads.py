import datetime as dt
from typing import Any, Optional

import pytest
from unittest import mock

from parameterized import parameterized
from requests import Request, Session

from products.warehouse_sources.sources.reddit_ads._config import RedditAdsSourceConfig
from products.warehouse_sources.sources.reddit_ads.reddit_ads import (
    RedditAdsApiError,
    RedditAdsPaginator,
    _get_incremental_date_range,
    get_resource,
    list_business_ad_accounts,
    list_businesses,
)
from products.warehouse_sources.sources.reddit_ads.settings import REDDIT_ADS_CONFIG
from products.warehouse_sources.sources.reddit_ads.source import RedditAdsSource
from products.warehouse_sources.sources.sdk import IntegrationAccountListingError
from products.warehouse_sources.sources.sdk.internals import Any_Source_Errors
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    always,
    error_message_matches,
    scripted_network,
)


class TestRedditAdsHelperFunctions:
    """Test helper functions in reddit_ads.py."""

    def test_get_incremental_date_range_with_date(self):
        last_value = dt.date(2024, 3, 15)
        starts_at, ends_at = _get_incremental_date_range(True, last_value)

        assert starts_at == "2024-03-15T00:00:00Z"
        assert ends_at.endswith(":00:00Z")  # Should be next hour (rounded to hour)

    def test_get_incremental_date_range_with_invalid_string(self):
        last_value = "invalid-date"
        starts_at, ends_at = _get_incremental_date_range(True, last_value)

        # Should fall back to initial_datetime
        assert starts_at is not None
        assert ends_at.endswith(":00:00Z")  # Should be next hour (rounded to hour)

    def test_get_incremental_date_range_no_incremental(self):
        starts_at, ends_at = _get_incremental_date_range(False)

        # Should use initial_datetime
        assert starts_at is not None
        assert ends_at.endswith(":00:00Z")  # Should be next hour (rounded to hour)


class TestGetResource:
    """Test get_resource function."""

    def test_get_resource_campaigns_incremental(self):
        resource = get_resource("campaigns", "test_account", True, dt.datetime(2024, 3, 15, 14, 30))

        assert isinstance(resource["write_disposition"], dict)
        write_disposition = resource["write_disposition"]
        assert write_disposition["disposition"] == "merge"
        assert write_disposition["strategy"] == "upsert"
        assert isinstance(resource["endpoint"], dict)
        endpoint_params = resource["endpoint"]["params"]
        assert endpoint_params is not None
        assert "modified_at[after]" in endpoint_params

    def test_get_resource_unknown_endpoint(self):
        with pytest.raises(ValueError, match="Unknown endpoint: unknown_endpoint"):
            get_resource("unknown_endpoint", "test_account", False)

    @parameterized.expand(
        [
            ("ad_account", "/ad_accounts/test_account"),
            ("custom_audiences", "/ad_accounts/test_account/custom_audiences"),
            ("saved_audiences", "/ad_accounts/test_account/saved_audiences"),
            ("pixels", "/ad_accounts/test_account/pixels"),
            ("funding_instruments", "/ad_accounts/test_account/funding_instruments"),
            ("lead_gen_forms", "/ad_accounts/test_account/lead_gen_forms"),
            ("profiles", "/ad_accounts/test_account/profiles"),
        ]
    )
    def test_account_scoped_list_endpoints_bind_the_account_id(self, endpoint: str, expected_path: str) -> None:
        resource = get_resource(endpoint, "test_account", False)

        assert isinstance(resource["endpoint"], dict)
        assert resource["endpoint"]["path"] == expected_path
        assert resource["endpoint"]["method"] == "GET"


class TestBreakdownReportEndpoints:
    """Reddit returns breakdowns as extra dimensions on the same report request, so each dimension is
    its own table. The request body has two hard constraints these tests pin down."""

    BREAKDOWN_TABLES = [
        ("campaign_country_report", "COUNTRY", "country"),
        ("campaign_gender_report", "GENDER", "gender"),
        ("campaign_placement_report", "PLACEMENT", "placement"),
        ("campaign_community_report", "COMMUNITY", "community"),
        ("campaign_os_type_report", "OS_TYPE", "os_type"),
        ("campaign_keyword_report", "KEYWORD", "keyword"),
    ]

    @parameterized.expand(BREAKDOWN_TABLES)
    def test_breakdowns_stay_within_reddits_three_dimension_cap(
        self, endpoint: str, breakdown: str, column: str
    ) -> None:
        resource = get_resource(endpoint, "test_account", False)

        assert isinstance(resource["endpoint"], dict)
        body = resource["endpoint"]["json"]
        assert body is not None
        assert body["data"]["breakdowns"] == ["CAMPAIGN_ID", "DATE", breakdown]

    @parameterized.expand(BREAKDOWN_TABLES)
    def test_breakdown_column_is_part_of_the_primary_key(self, endpoint: str, breakdown: str, column: str) -> None:
        # Rows only differ by the breakdown value, so leaving it out collapses every dimension value
        # for a campaign-day onto one row.
        assert REDDIT_ADS_CONFIG[endpoint].resource["primary_key"] == ["campaign_id", "date", column]

    @parameterized.expand(
        [
            # Dimensions Reddit accepts in both `breakdowns` and `fields` must be requested as a field,
            # otherwise the response carries no column to key the row on.
            ("campaign_country_report", "COUNTRY", True),
            ("campaign_gender_report", "GENDER", True),
            ("campaign_placement_report", "PLACEMENT", True),
            ("campaign_community_report", "COMMUNITY", True),
            # `OS_TYPE` is a valid breakdown but is not a member of Reddit's `fields` enum — asking for
            # it as a field is rejected and fails the whole report request.
            ("campaign_os_type_report", "OS_TYPE", False),
            # `KEYWORD`'s membership of the `fields` enum is unconfirmed, so it is requested as a
            # breakdown only rather than risking a rejected report request.
            ("campaign_keyword_report", "KEYWORD", False),
        ]
    )
    def test_dimension_is_requested_as_a_field_only_when_reddit_allows_it(
        self, endpoint: str, breakdown: str, expected_in_fields: bool
    ) -> None:
        resource = get_resource(endpoint, "test_account", False)

        assert isinstance(resource["endpoint"], dict)
        body = resource["endpoint"]["json"]
        assert body is not None
        assert (breakdown in body["data"]["fields"]) is expected_in_fields


class TestRedditAdsPaginator:
    """Test RedditAdsPaginator class."""

    def test_update_state_invalid_json(self):
        paginator = RedditAdsPaginator()

        mock_response = mock.MagicMock()
        mock_response.json.side_effect = Exception("Invalid JSON")

        paginator.update_state(mock_response)

        assert paginator._next_url is None
        assert paginator._has_next_page is False

    @parameterized.expand(
        [
            ("fresh_paginator", None, None),
            (
                "after_update_with_next_url",
                {"pagination": {"next_url": "https://api.reddit.com/page-2"}},
                {"next_url": "https://api.reddit.com/page-2"},
            ),
            ("after_terminal_page", {"pagination": {}}, None),
        ]
    )
    def test_get_resume_state(
        self, _name: str, response_body: Optional[dict[str, Any]], expected: Optional[dict[str, Any]]
    ) -> None:
        paginator = RedditAdsPaginator()
        if response_body is not None:
            mock_response = mock.MagicMock()
            mock_response.json.return_value = response_body
            paginator.update_state(mock_response)

        assert paginator.get_resume_state() == expected

    def test_redirect_to_next_url_stops_the_url_from_growing(self) -> None:
        """The prepared URL must not grow as pages advance.

        The REST client reuses one `Request` across pages and seeds `page.size` in its params.
        Reddit's `next_url` already carries `page.size`, so without clearing the params `requests`
        appends `page.size` again on every page and the URL grows until Reddit returns 414.
        """
        session = Session()
        base_url = "https://ads-api.reddit.com/api/v3/ad_accounts/a1/reports"
        request = Request(method="GET", url=base_url, params={"page.size": 100})

        paginator = RedditAdsPaginator()
        paginator.init_request(request)

        prepared_urls = [session.prepare_request(request).url or ""]
        for page in range(2, 6):
            paginator._next_url = f"{base_url}?page={page}&page.size=100"
            paginator.update_request(request)
            prepared_urls.append(session.prepare_request(request).url or "")

        # Each redirect swaps in the next self-contained URL, so `page.size` appears once per page.
        for url in prepared_urls:
            assert url.count("page.size") == 1

    @parameterized.expand(
        [
            ("no_seed", None),
            ("seeded", "https://api.reddit.com/page-3"),
        ]
    )
    def test_init_request(self, _name: str, seed_url: Optional[str]) -> None:
        paginator = RedditAdsPaginator()
        if seed_url is not None:
            paginator.set_resume_state({"next_url": seed_url})

        mock_request = mock.MagicMock()
        original_url = mock_request.url
        paginator.init_request(mock_request)

        if seed_url is not None:
            assert mock_request.url == seed_url
        else:
            assert mock_request.url == original_url


class TestListBusinessesAndAdAccounts:
    @staticmethod
    def _page(body: dict, status: int = 200) -> ScriptedResponse:
        return ScriptedResponse(status=status, json=body)

    def test_follows_next_url_across_pages(self):
        script = [
            self._page(
                {
                    "data": [{"id": "b1"}],
                    "pagination": {"next_url": "https://ads-api.reddit.com/api/v3/me/businesses?page=2"},
                }
            ),
            self._page({"data": [{"id": "b2"}], "pagination": {"next_url": None}}),
        ]

        with scripted_network(script) as network:
            businesses = list_businesses("token")

        assert [business["id"] for business in businesses] == ["b1", "b2"]
        assert network.requests_log[1].url == "https://ads-api.reddit.com/api/v3/me/businesses?page=2"

    def test_ad_accounts_are_requested_per_business(self):
        with scripted_network([self._page({"data": [{"id": "a2_1"}], "pagination": {}})]) as network:
            accounts = list_business_ad_accounts("token", "biz-1")

        assert [account["id"] for account in accounts] == ["a2_1"]
        assert network.requests_log[0].url == "https://ads-api.reddit.com/api/v3/businesses/biz-1/ad_accounts"

    def test_error_response_carries_the_api_status_code(self):
        with scripted_network([self._page({}, status=401)]):
            with pytest.raises(RedditAdsApiError) as excinfo:
                list_businesses("token")

        assert excinfo.value.api_status_code == 401

    def test_listing_session_disables_redirects_and_redacts_token(self):
        with scripted_network([self._page({"data": [], "pagination": {}})]) as network:
            list_businesses("secret-token")

        assert network.session_options[0]["allow_redirects"] is False
        assert "secret-token" in network.session_options[0]["redact_values"]

    def test_cross_origin_next_url_is_rejected_without_resending_token(self):
        script = [
            self._page(
                {
                    "data": [{"id": "b1"}],
                    "pagination": {"next_url": "https://evil.example.com/api/v3/me/businesses?page=2"},
                }
            ),
        ]

        with scripted_network(script) as network:
            with pytest.raises(IntegrationAccountListingError):
                list_businesses("token")

        # Only the first request (to the trusted origin) was made; the token never reached the foreign host.
        assert len(network.requests_log) == 1

    def test_relative_next_url_resolves_against_the_reddit_origin(self):
        script = [
            self._page({"data": [{"id": "b1"}], "pagination": {"next_url": "/api/v3/me/businesses?page=2"}}),
            self._page({"data": [{"id": "b2"}], "pagination": {}}),
        ]

        with scripted_network(script) as network:
            businesses = list_businesses("token")

        assert [business["id"] for business in businesses] == ["b1", "b2"]
        assert network.requests_log[1].url == "https://ads-api.reddit.com/api/v3/me/businesses?page=2"


class TestRedditAdsListEndpointTransport:
    """Behaviour of the endpoints added on top of the original six."""

    def test_structured_posts_are_fanned_out_over_every_profile(self):
        # Reddit hangs creatives off profiles, not off the ad account, so this is the only endpoint
        # that has to walk a parent list first.
        integration = mock.MagicMock(access_token="test_token")
        driver = SourceDriver(RedditAdsSource(), RedditAdsSourceConfig(reddit_integration_id=456, account_id="789"))
        with mock.patch.object(RedditAdsSource, "get_oauth_integration", return_value=integration):
            result = driver.run(
                "structured_posts",
                [
                    ScriptedResponse(json={"data": [{"id": "t2_p1"}, {"id": "t2_p2"}], "pagination": {}}),
                    ScriptedResponse(json={"data": [{"id": "post-1", "profile_id": None}], "pagination": {}}),
                    ScriptedResponse(json={"data": [{"id": "post-2", "profile_id": None}], "pagination": {}}),
                ],
            )

        requested = result.urls
        assert requested[0].startswith("https://ads-api.reddit.com/api/v3/ad_accounts/789/profiles")
        assert "/profiles/t2_p1/structured_posts" in requested[1]
        assert "/profiles/t2_p2/structured_posts" in requested[2]

        # The parent id is authoritative: post rows carry a nullable `profile_id`, but the primary key
        # is (profile_id, id), so an unpopulated one would collapse posts across profiles.
        assert [(row["profile_id"], row["id"]) for row in result.rows] == [("t2_p1", "post-1"), ("t2_p2", "post-2")]

    @parameterized.expand([("profiles",), ("structured_posts",)])
    def test_profiles_bad_request_stays_retryable_with_its_own_message(self, schema: str):
        # Reddit has answered the profiles list with 400 for every ad account at once during its
        # own outages, so a 400 there must not switch the schema off.
        source = RedditAdsSource()
        integration = mock.MagicMock(access_token="test_token")
        driver = SourceDriver(source, RedditAdsSourceConfig(reddit_integration_id=456, account_id="789"))
        with mock.patch.object(RedditAdsSource, "get_oauth_integration", return_value=integration):
            result = driver.run(schema, always(ScriptedResponse(status=400)))

        error = str(result.raised)
        assert "/profiles?page.size=100" in error
        assert not error_message_matches(error, {**Any_Source_Errors, **source.get_non_retryable_errors()})
        assert [message for key, message in source.get_retry_exhausted_errors().items() if key in error] == [
            "Reddit Ads didn't return this ad account's profiles, so this sync didn't finish. If it keeps failing, "
            "check that the account has community profiles enabled."
        ]
