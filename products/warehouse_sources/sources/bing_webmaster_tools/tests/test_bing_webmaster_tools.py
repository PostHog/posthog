import json
import datetime as dt
from typing import Any, Optional

import pytest
from unittest import mock

import requests

from products.warehouse_sources.sources.bing_webmaster_tools import bing_webmaster_tools
from products.warehouse_sources.sources.bing_webmaster_tools._config import BingWebmasterToolsSourceConfig
from products.warehouse_sources.sources.bing_webmaster_tools.bing_webmaster_tools import (
    NON_JSON_BODY_EXCERPT_CHARS,
    BingWebmasterToolsError,
    BingWebmasterToolsNonJSONError,
    _request,
    _stats_row,
    parse_site_urls,
    parse_wcf_date,
    select_site_urls,
    validate_credentials,
)
from products.warehouse_sources.sources.bing_webmaster_tools.settings import BASE_URL
from products.warehouse_sources.sources.bing_webmaster_tools.source import BingWebmasterToolsSource
from products.warehouse_sources.sources.sdk import RetryableHTTPError, max_retry_after_seconds
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    error_message_matches,
    scripted_network,
)

_SITES = [
    {
        "__type": "Site:#Microsoft.Bing.Webmaster.Api",
        "Url": "https://example.com/",
        "IsVerified": True,
        "AuthenticationCode": "258CAD36B9EEE22F1CFDEB4C239D26BB",
        "DnsVerificationCode": "258cad36b9eee22f1cfdeb4c239d26bb.example.com",
    },
    {
        "__type": "Site:#Microsoft.Bing.Webmaster.Api",
        "Url": "http://unverified.example.org",
        "IsVerified": False,
        "AuthenticationCode": "AAAA",
        "DnsVerificationCode": "aaaa.unverified.example.org",
    },
]

_QUERY_STATS = [
    {
        "__type": "QueryStats:#Microsoft.Bing.Webmaster.Api",
        "AvgClickPosition": 18,
        "AvgImpressionPosition": 17,
        "Clicks": 15,
        "Date": "/Date(1316156400000-0700)/",
        "Impressions": 100,
        "Query": "query",
    },
]


def _response(status: int = 200, body: Optional[Any] = None, json_error: bool = False) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 300
    if json_error:
        resp.json.side_effect = ValueError("no json")
        resp.text = "<html>error</html>"
    else:
        resp.json.return_value = body
        resp.text = json.dumps(body)
    if not resp.ok:
        resp.raise_for_status.side_effect = requests.HTTPError(
            f"{status} Client Error: Bad Request for url: {BASE_URL}/GetUserSites?apikey=super-secret-key",
            response=resp,
        )
    return resp


def _session(responses: dict[str, mock.MagicMock]) -> mock.MagicMock:
    """Fake tracked session routing by API method name in the request URL."""
    session = mock.MagicMock()

    def _get(url: str, params: Any = None, timeout: Any = None) -> mock.MagicMock:
        method = url.rsplit("/", 1)[-1]
        return responses[method]

    session.get.side_effect = _get
    return session


class TestParseWcfDate:
    @pytest.mark.parametrize(
        "value, expected",
        [
            # Doc sample: midnight Pacific serialized as UTC millis plus the local offset.
            ("/Date(1316156400000-0700)/", dt.date(2011, 9, 16)),
            # Without the offset the UTC calendar date is what the instant means.
            ("/Date(1316156400000)/", dt.date(2011, 9, 16)),
            # East-of-UTC offset pushes the local date past midnight; ignoring it would
            # yield the previous day.
            ("/Date(82800000+0200)/", dt.date(1970, 1, 2)),
        ],
    )
    def test_parses_wcf_dates(self, value, expected):
        assert parse_wcf_date(value) == expected

    @pytest.mark.parametrize(
        "value",
        ["2011-09-16", "", "/Date()/", "/Date(abc)/", None, 1316156400000, {"Date": "x"}],
    )
    def test_unparseable_returns_none(self, value):
        assert parse_wcf_date(value) is None


class TestStatsRow:
    def test_normalizes_keys_parses_date_and_stamps_site(self):
        row = _stats_row(_QUERY_STATS[0], "https://example.com/")

        assert row == {
            "avg_click_position": 18,
            "avg_impression_position": 17,
            "clicks": 15,
            "date": dt.date(2011, 9, 16),
            "impressions": 100,
            "query": "query",
            "site_url": "https://example.com/",
        }

    def test_missing_date_fails_loudly(self):
        item = {key: value for key, value in _QUERY_STATS[0].items() if key != "Date"}

        with pytest.raises(KeyError):
            _stats_row(item, "https://example.com/")


class TestSiteSelection:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            (None, []),
            ("", []),
            ("  \n \n", []),
            ("https://example.com/", ["https://example.com/"]),
            ("https://a.com/\n\nhttps://b.com", ["https://a.com/", "https://b.com"]),
            # Duplicates (also with slash/case variance) are dropped so one site can't be
            # fanned out twice and seed duplicate primary keys within one sync.
            ("https://a.com/\nhttps://A.com", ["https://a.com/"]),
        ],
    )
    def test_parse_site_urls(self, raw, expected):
        assert parse_site_urls(raw) == expected

    def test_filter_matching_no_verified_site_raises(self):
        with pytest.raises(ValueError, match="not verified sites on the connected account"):
            select_site_urls(_SITES, ["http://unverified.example.org"])

    @pytest.mark.parametrize("filter_url", ["example.com", "example.com/", "EXAMPLE.COM"])
    def test_bare_hostname_resolves_to_the_verified_site(self, filter_url):
        # Bing lists sites with a scheme, so a hostname typed without one matches no site key even
        # though exactly one verified site carries that host.
        assert select_site_urls(_SITES, [filter_url]) == ["https://example.com/"]

    def test_two_spellings_of_one_site_are_not_synced_twice(self):
        assert select_site_urls(_SITES, ["example.com", "https://example.com/"]) == ["https://example.com/"]

    def test_ambiguous_bare_hostname_names_every_verified_form(self):
        # Both schemes are verified separately in Bing, so picking one would silently sync the
        # wrong site's stats.
        sites = [
            {"Url": "https://example.com/", "IsVerified": True},
            {"Url": "http://example.com/", "IsVerified": True},
        ]
        with pytest.raises(ValueError, match=r"'https://example.com/' and 'http://example.com/'"):
            select_site_urls(sites, ["example.com"])

    @pytest.mark.parametrize(
        "sites, filter_url, expected_hint",
        [
            # Listed on the account but ownership is not verified yet.
            (
                [{"Url": "https://example.com/", "IsVerified": False}],
                "https://example.com",
                "Bing hasn't verified 'https://example.com/' on your account yet.",
            ),
            (
                [{"Url": "https://www.example.com/", "IsVerified": False}],
                "example.com",
                "Bing hasn't verified 'https://www.example.com/' on your account yet.",
            ),
            # Verified under the other www form.
            (
                [{"Url": "https://example.com/", "IsVerified": True}],
                "https://www.example.com/",
                "For 'https://www.example.com/', your account has 'https://example.com/'.",
            ),
            (
                [{"Url": "https://www.example.com/", "IsVerified": True}],
                "example.com",
                "For 'example.com', your account has 'https://www.example.com/'.",
            ),
            # Verified under the other scheme, or a mistyped one.
            (
                [{"Url": "http://example.com/", "IsVerified": True}],
                "https://example.com/",
                "For 'https://example.com/', your account has 'http://example.com/'.",
            ),
            (
                [{"Url": "https://example.com/", "IsVerified": True}],
                "htttps://example.com",
                "For 'htttps://example.com', your account has 'https://example.com/'.",
            ),
            # Verified only as a path prefix on the same host.
            (
                [{"Url": "https://www.example.com/blog/", "IsVerified": True}],
                "https://www.example.com/",
                "For 'https://www.example.com/', your account has 'https://www.example.com/blog/'.",
            ),
            # A verified near-miss wins over an unverified one on the same host.
            (
                [
                    {"Url": "https://www.example.com/", "IsVerified": False},
                    {"Url": "https://example.com/", "IsVerified": True},
                ],
                "http://www.example.com",
                "For 'http://www.example.com', your account has 'https://example.com/'.",
            ),
        ],
    )
    def test_missing_site_points_at_what_the_account_lists(self, sites, filter_url, expected_hint):
        with pytest.raises(ValueError) as exc_info:
            select_site_urls(sites, [filter_url])

        message = str(exc_info.value)
        assert message.startswith("These site URLs are not verified sites on the connected account")
        assert expected_hint in message
        assert message.endswith("clear the field to sync every verified site.")

    @pytest.mark.parametrize("filter_url", ["https://other.example.net", "other.example.net", "https://"])
    def test_missing_site_with_no_near_miss_has_no_hint(self, filter_url):
        sites = [{"Url": "https://example.com/", "IsVerified": True}]
        with pytest.raises(ValueError) as exc_info:
            select_site_urls(sites, [filter_url])

        message = str(exc_info.value)
        assert "your account" not in message
        assert f"account: {filter_url}. Enter each site exactly" in message

    def test_near_miss_hint_names_at_most_three_sites(self):
        sites = [{"Url": f"https://example.com/{path}/", "IsVerified": True} for path in "abcde"]
        with pytest.raises(ValueError) as exc_info:
            select_site_urls(sites, ["https://www.example.com"])

        message = str(exc_info.value)
        assert "'https://example.com/c/'" in message
        assert "'https://example.com/d/'" not in message

    def test_each_missing_site_gets_its_own_hint(self):
        sites = [
            {"Url": "https://example.com/", "IsVerified": True},
            {"Url": "https://example.org/", "IsVerified": False},
        ]
        with pytest.raises(ValueError) as exc_info:
            select_site_urls(sites, ["https://www.example.com", "https://example.org"])

        message = str(exc_info.value)
        assert "For 'https://www.example.com', your account has 'https://example.com/'." in message
        assert "Bing hasn't verified 'https://example.org/' on your account yet." in message


class TestRequest:
    def test_api_fault_message_is_surfaced(self):
        session = _session({"GetUserSites": _response(400, {"ErrorCode": 3, "Message": "InvalidApiKey"})})

        with pytest.raises(BingWebmasterToolsError, match="InvalidApiKey"):
            _request(session, "key", "GetUserSites")

    @pytest.mark.parametrize("fault", ["ThrottleUser", "ThrottleIP"])
    def test_throttle_fault_defers_the_retry_instead_of_resending(self, fault):
        # Resending at once only spends more of a quota that has already run out. The retry_after
        # must be longer than the in-process retry waits, so the request goes out once and the
        # activity defers its next attempt by that much.
        session = _session({"GetQueryStats": _response(400, {"ErrorCode": 0, "Message": f"ERROR!!! {fault}"})})

        with pytest.raises(RetryableHTTPError) as exc_info:
            _request(session, "key", "GetQueryStats")

        assert str(exc_info.value) == f"Bing Webmaster Tools GetQueryStats failed with status 400: ERROR!!! {fault}"
        assert isinstance(exc_info.value, BingWebmasterToolsError)
        assert exc_info.value.retry_after is not None
        assert exc_info.value.retry_after > max_retry_after_seconds()
        assert session.get.call_count == 1

    def test_faultless_http_error_redacts_api_key(self):
        session = _session({"GetUserSites": _response(400, body=None, json_error=True)})

        with pytest.raises(requests.HTTPError) as exc_info:
            _request(session, "super-secret-key", "GetUserSites")

        assert "super-secret-key" not in str(exc_info.value)
        assert "apikey=REDACTED" in str(exc_info.value)

    @pytest.mark.parametrize("exc_type", [requests.ConnectionError, requests.ReadTimeout])
    def test_transport_error_redacts_api_key(self, exc_type):
        # Connection/timeout errors embed the request URL in their message; the stringified
        # error reaches logs and the schema's stored error, so the key must not survive.
        session = mock.MagicMock()
        session.get.side_effect = exc_type(
            "HTTPSConnectionPool(host='ssl.bing.com', port=443): Max retries exceeded with url: "
            "/webmaster/api.svc/json/GetUserSites?apikey=super-secret-key"
        )

        with pytest.raises(exc_type) as exc_info:
            _request(session, "super-secret-key", "GetUserSites")

        assert "super-secret-key" not in str(exc_info.value)
        assert "apikey=REDACTED" in str(exc_info.value)

    @pytest.mark.parametrize("body", [{"unexpected": True}, {"d": "not-a-list"}, [1, 2], None])
    def test_unexpected_response_shape_raises(self, body):
        session = _session({"GetUserSites": _response(200, body)})

        with pytest.raises(BingWebmasterToolsError, match="unexpected response shape"):
            _request(session, "key", "GetUserSites")

    def test_chunked_encoding_error_is_retried(self):
        # A connection reset mid-download surfaces as `ChunkedEncodingError`, a sibling of
        # `ConnectionError` (not a subclass) that the HTTP adapter's own retries never cover: the
        # body is read lazily, after the adapter's retry loop around connecting has already
        # returned. Without its own retry, one dropped connection fails the whole sync.
        session = mock.MagicMock()
        session.get.side_effect = [
            requests.exceptions.ChunkedEncodingError(
                "(\"Connection broken: InvalidChunkLength(got length b'', 0 bytes read)\", ...)"
            ),
            _response(200, {"d": _SITES}),
        ]

        result = _request(session, "key", "GetUserSites")

        assert result == _SITES
        assert session.get.call_count == 2


class TestGetRows:
    def _driver(self) -> SourceDriver:
        return SourceDriver(BingWebmasterToolsSource(), BingWebmasterToolsSourceConfig(api_key="key"))

    def test_sites_rows_keep_only_url_and_verification(self):
        # Ownership-verification tokens must not reach the warehouse.
        result = self._driver().run("sites", [ScriptedResponse(json={"d": _SITES})])

        assert result.raised is None
        assert result.items == [
            [
                {"url": "https://example.com/", "is_verified": True},
                {"url": "http://unverified.example.org", "is_verified": False},
            ]
        ]

    def test_stats_fan_out_over_verified_sites_only(self):
        result = self._driver().run(
            "query_stats",
            [ScriptedResponse(json={"d": _SITES}), ScriptedResponse(json={"d": _QUERY_STATS})],
        )

        assert result.raised is None
        assert result.paths == [
            "/webmaster/api.svc/json/GetUserSites",
            "/webmaster/api.svc/json/GetQueryStats",
        ]
        assert result.requests[1].param("siteUrl") == "https://example.com/"
        assert result.items == [
            [
                {
                    "avg_click_position": 18,
                    "avg_impression_position": 17,
                    "clicks": 15,
                    "date": dt.date(2011, 9, 16),
                    "impressions": 100,
                    "query": "query",
                    "site_url": "https://example.com/",
                }
            ]
        ]

    def test_page_query_stats_fan_out_over_distinct_top_pages(self):
        page_stats = [
            {**_QUERY_STATS[0], "Query": "https://example.com/a"},
            {**_QUERY_STATS[0], "Query": "https://example.com/a", "Date": "/Date(1316761200000-0700)/"},
            {**_QUERY_STATS[0], "Query": "https://example.com/b"},
        ]
        result = self._driver().run(
            "page_query_stats",
            [
                ScriptedResponse(json={"d": _SITES}),
                ScriptedResponse(json={"d": page_stats}),
                ScriptedResponse(json={"d": _QUERY_STATS}),
                ScriptedResponse(json={"d": []}),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/webmaster/api.svc/json/GetUserSites",
            "/webmaster/api.svc/json/GetPageStats",
            "/webmaster/api.svc/json/GetPageQueryStats",
            "/webmaster/api.svc/json/GetPageQueryStats",
        ]
        assert [r.param("page") for r in result.requests[2:]] == ['"https://example.com/a"', '"https://example.com/b"']
        assert [(row["page"], row["query"], row["site_url"]) for row in result.rows] == [
            ("https://example.com/a", "query", "https://example.com/")
        ]

    def test_page_query_stats_fans_out_only_over_the_pages_with_the_most_clicks(self):
        # GetPageStats lists every page with traffic, and each one costs a request against the
        # per-key quota, so only the busiest pages are fanned out.
        page_stats = [
            {**_QUERY_STATS[0], "Query": "https://example.com/quiet", "Clicks": 0, "Impressions": 10},
            {**_QUERY_STATS[0], "Query": "https://example.com/steady", "Clicks": 2},
            {**_QUERY_STATS[0], "Query": "https://example.com/seen", "Clicks": 0, "Impressions": 50},
            {**_QUERY_STATS[0], "Query": "https://example.com/busy", "Clicks": 3},
            {
                **_QUERY_STATS[0],
                "Query": "https://example.com/steady",
                "Clicks": 2,
                "Date": "/Date(1316761200000-0700)/",
            },
        ]
        with mock.patch.object(bing_webmaster_tools, "MAX_PAGE_QUERY_STATS_PAGES", 3):
            result = self._driver().run(
                "page_query_stats",
                [
                    ScriptedResponse(json={"d": _SITES}),
                    ScriptedResponse(json={"d": page_stats}),
                    *[ScriptedResponse(json={"d": []}) for _ in range(3)],
                ],
            )

        assert result.raised is None
        assert [r.param("page") for r in result.requests[2:]] == [
            '"https://example.com/steady"',
            '"https://example.com/busy"',
            '"https://example.com/seen"',
        ]

    @pytest.mark.parametrize(
        "rejected_page_response",
        [
            # Bing rejects a page GetPageStats itself just listed with an ApiFault.
            ScriptedResponse(status=400, json={"ErrorCode": 38, "Message": "ERROR!!! InvalidUrl"}),
            # Bing can also reject a page with a non-JSON (here, empty) body instead of a fault.
            ScriptedResponse(status=200, body=b""),
        ],
    )
    def test_page_query_stats_skips_a_page_bing_rejects(self, rejected_page_response):
        # GetPageStats and GetPageQueryStats can disagree about which pages are valid: Bing can
        # reject a page GetPageStats itself just listed. That page's stats should be skipped
        # without losing the other pages' data.
        page_stats = [
            {**_QUERY_STATS[0], "Query": "https://example.com/a"},
            {**_QUERY_STATS[0], "Query": "https://example.com/b"},
        ]
        result = self._driver().run(
            "page_query_stats",
            [
                ScriptedResponse(json={"d": _SITES}),
                ScriptedResponse(json={"d": page_stats}),
                rejected_page_response,
                ScriptedResponse(json={"d": _QUERY_STATS}),
            ],
        )

        assert result.raised is None
        assert [(row["page"], row["query"], row["site_url"]) for row in result.rows] == [
            ("https://example.com/b", "query", "https://example.com/")
        ]

    def test_link_counts_walk_every_page(self):
        def links_page(url: str) -> ScriptedResponse:
            return ScriptedResponse(
                json={
                    "d": {
                        "__type": "LinkCounts:#Microsoft.Bing.Webmaster.Api",
                        "Links": [{"__type": "LinkCount:#Microsoft.Bing.Webmaster.Api", "Count": 14, "Url": url}],
                        "TotalPages": 2,
                    }
                }
            )

        result = self._driver().run(
            "link_counts",
            [
                ScriptedResponse(json={"d": _SITES}),
                links_page("https://example.com/a"),
                links_page("https://example.com/b"),
            ],
        )

        assert result.raised is None
        assert [r.param("page") for r in result.requests[1:]] == ["0", "1"]
        assert result.rows == [
            {"count": 14, "url": "https://example.com/a", "site_url": "https://example.com/"},
            {"count": 14, "url": "https://example.com/b", "site_url": "https://example.com/"},
        ]

    def test_url_links_fan_out_over_the_most_linked_pages(self):
        def link_counts_page(counts: dict[str, int]) -> ScriptedResponse:
            links = [
                {"__type": "LinkCount:#Microsoft.Bing.Webmaster.Api", "Count": c, "Url": u} for u, c in counts.items()
            ]
            return ScriptedResponse(json={"d": {"Links": links, "TotalPages": 2}})

        def link_details_page(details: list[dict[str, Any]]) -> ScriptedResponse:
            items = [{"__type": "LinkDetail:#Microsoft.Bing.Webmaster.Api", **detail} for detail in details]
            return ScriptedResponse(
                json={"d": {"__type": "LinkDetails:#Microsoft.Bing.Webmaster.Api", "Details": items, "TotalPages": 3}}
            )

        with (
            mock.patch.object(bing_webmaster_tools, "MAX_URL_LINKS_PAGES", 1),
            mock.patch.object(bing_webmaster_tools, "MAX_URL_LINKS_RESULT_PAGES", 2),
        ):
            result = self._driver().run(
                "url_links",
                [
                    ScriptedResponse(json={"d": _SITES}),
                    link_counts_page({"https://example.com/quiet": 3}),
                    link_counts_page({"https://example.com/popular": 9}),
                    link_details_page(
                        [
                            {"AnchorText": "docs", "Url": "https://referrer.example.org/a"},
                            {"AnchorText": None, "Url": "https://referrer.example.org/b"},
                        ]
                    ),
                    # Bing can list the same referring link again on a later page of results.
                    link_details_page([{"AnchorText": "docs", "Url": "https://referrer.example.org/a"}]),
                ],
            )

        assert result.raised is None
        url_links_requests = result.requests[3:]
        assert [(r.param("link"), r.param("page")) for r in url_links_requests] == [
            ('"https://example.com/popular"', "0"),
            ('"https://example.com/popular"', "1"),
        ]
        assert result.rows == [
            {
                "page": "https://example.com/popular",
                "url": "https://referrer.example.org/a",
                "anchor_text": "docs",
                "site_url": "https://example.com/",
            },
            {
                "page": "https://example.com/popular",
                "url": "https://referrer.example.org/b",
                "anchor_text": "",
                "site_url": "https://example.com/",
            },
        ]

    def test_url_links_skip_a_page_bing_rejects(self):
        link_counts = {
            "Links": [
                {"Count": 5, "Url": "https://example.com/a"},
                {"Count": 4, "Url": "https://example.com/b"},
            ],
            "TotalPages": 1,
        }
        result = self._driver().run(
            "url_links",
            [
                ScriptedResponse(json={"d": _SITES}),
                ScriptedResponse(json={"d": link_counts}),
                ScriptedResponse(status=400, json={"ErrorCode": 38, "Message": "ERROR!!! InvalidUrl"}),
                ScriptedResponse(
                    json={"d": {"Details": [{"AnchorText": "b", "Url": "https://ref.example.org/"}], "TotalPages": 1}}
                ),
            ],
        )

        assert result.raised is None
        assert [(row["page"], row["url"]) for row in result.rows] == [
            ("https://example.com/b", "https://ref.example.org/")
        ]

    @pytest.mark.parametrize(
        "result_pages",
        [
            # An empty body that every retry gets again is not a rejected URL. A skip would delete the
            # page's links on this full refresh.
            [ScriptedResponse(status=200, body=b"")] * 5,
            # Bing already served the page, so a bad later result page must not cut its links short.
            [
                ScriptedResponse(
                    json={"d": {"Details": [{"AnchorText": "a", "Url": "https://ref.example.org/"}], "TotalPages": 2}}
                ),
                *[ScriptedResponse(status=200, body=b"")] * 5,
            ],
        ],
    )
    def test_url_links_failure_that_is_not_a_rejected_url_fails_the_sync(self, result_pages):
        result = self._driver().run(
            "url_links",
            [
                ScriptedResponse(json={"d": _SITES}),
                ScriptedResponse(
                    json={"d": {"Links": [{"Count": 5, "Url": "https://example.com/a"}], "TotalPages": 1}}
                ),
                *result_pages,
            ],
        )

        assert isinstance(result.raised, BingWebmasterToolsError)

    @pytest.mark.parametrize(
        "non_json_reply",
        [
            pytest.param(ScriptedResponse(status=200, body=b""), id="empty"),
            pytest.param(ScriptedResponse(status=200, body=b"<html><body>Error</body></html>"), id="html"),
        ],
    )
    @pytest.mark.parametrize(
        "endpoint, script, retried_path",
        [
            # `None` marks where the non-JSON reply goes.
            ("sites", [None, ScriptedResponse(json={"d": _SITES})], "GetUserSites"),
            (
                "query_stats",
                [ScriptedResponse(json={"d": _SITES}), None, ScriptedResponse(json={"d": _QUERY_STATS})],
                "GetQueryStats",
            ),
            (
                "link_counts",
                [
                    ScriptedResponse(json={"d": _SITES}),
                    None,
                    ScriptedResponse(
                        json={"d": {"Links": [{"Count": 5, "Url": "https://example.com/a"}], "TotalPages": 1}}
                    ),
                ],
                "GetLinkCounts",
            ),
        ],
    )
    def test_site_level_call_retries_a_non_json_reply(self, non_json_reply, endpoint, script, retried_path):
        replies = [non_json_reply if reply is None else reply for reply in script]

        result = self._driver().run(endpoint, replies)

        assert result.raised is None
        assert result.rows
        assert result.paths.count(f"/webmaster/api.svc/json/{retried_path}") == 2

    def test_non_json_reply_that_never_clears_says_what_bing_sent(self):
        body = "<html><body>Service unavailable for /GetQueryStats?apikey=key " + "x" * 500 + "</body></html>"
        html = ScriptedResponse(status=200, body=body.encode())

        result = self._driver().run("query_stats", [ScriptedResponse(json={"d": _SITES}), *[html] * 5])

        excerpt = body[:NON_JSON_BODY_EXCERPT_CHARS].replace("apikey=key", "apikey=REDACTED")
        assert isinstance(result.raised, BingWebmasterToolsNonJSONError)
        assert str(result.raised) == (
            "Bing Webmaster Tools GetQueryStats returned a non-JSON response "
            f"(status 200, Content-Type application/json, body {excerpt!r})"
        )
        assert error_message_matches(str(result.raised), BingWebmasterToolsSource().get_retryable_errors())
        assert not error_message_matches(str(result.raised), BingWebmasterToolsSource().get_non_retryable_errors())

    def test_crawl_issues_rows_skip_entries_without_url(self):
        issues = [
            {
                "__type": "UrlWithCrawlIssues:#Microsoft.Bing.Webmaster.Api",
                "HttpCode": 200,
                "Issues": 32,
                "Url": "https://example.com/a",
                "InLinks": 10,
            },
            {
                "__type": "UrlWithCrawlIssues:#Microsoft.Bing.Webmaster.Api",
                "HttpCode": 404,
                "Issues": 4,
                "Url": None,
                "InLinks": 0,
            },
        ]
        result = self._driver().run(
            "crawl_issues", [ScriptedResponse(json={"d": _SITES}), ScriptedResponse(json={"d": issues})]
        )

        assert result.raised is None
        assert result.rows == [
            {
                "http_code": 200,
                "issues": 32,
                "url": "https://example.com/a",
                "in_links": 10,
                "site_url": "https://example.com/",
            }
        ]

    def test_rows_with_unparseable_dates_are_dropped(self):
        bad_row = {**_QUERY_STATS[0], "Date": "garbage", "Query": "other"}
        result = self._driver().run(
            "query_stats",
            [ScriptedResponse(json={"d": _SITES}), ScriptedResponse(json={"d": [*_QUERY_STATS, bad_row]})],
        )

        assert result.raised is None
        assert [row["query"] for row in result.rows] == ["query"]


class TestValidateCredentials:
    def _validate(self, response: ScriptedResponse, site_urls: str | None = None) -> tuple[bool, str | None]:
        with scripted_network([response]):
            return validate_credentials("key", site_urls)

    def test_valid_key_with_verified_site(self):
        assert self._validate(ScriptedResponse(json={"d": _SITES})) == (True, None)

    def test_invalid_api_key_fault_gives_key_guidance(self):
        ok, message = self._validate(ScriptedResponse(status=400, json={"ErrorCode": 3, "Message": "InvalidApiKey"}))

        assert ok is False
        assert message is not None and "API access" in message

    def test_faultless_400_gives_key_guidance(self):
        ok, message = self._validate(ScriptedResponse(status=400, body=b"<html>error</html>"))

        assert ok is False
        assert message is not None and "rejected the API key" in message

    def test_no_verified_sites_is_actionable(self):
        ok, message = self._validate(ScriptedResponse(json={"d": [_SITES[1]]}))

        assert ok is False
        assert message is not None and "no verified sites" in message

    def test_filter_matching_nothing_is_actionable(self):
        ok, message = self._validate(ScriptedResponse(json={"d": _SITES}), site_urls="https://other.example.net")

        assert ok is False
        assert message is not None and "not verified sites" in message
