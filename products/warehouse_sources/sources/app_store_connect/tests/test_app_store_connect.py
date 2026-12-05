import gzip
import json
import hashlib
import dataclasses
from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
import time_machine
from unittest.mock import MagicMock, patch

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from parameterized import parameterized

from products.warehouse_sources.sources.app_store_connect._config import AppStoreConnectSourceConfig
from products.warehouse_sources.sources.app_store_connect.app_store_connect import (
    _ANALYTICS_SNAPSHOT_DECISION_NAMESPACE,
    APP_STORE_CONNECT_AGREEMENT_REQUIRED_ERROR,
    APP_STORE_CONNECT_ANALYTICS_CREATE_FORBIDDEN_ERROR,
    APP_STORE_CONNECT_ANALYTICS_INACTIVE_ERROR,
    APP_STORE_CONNECT_HISTORY_SNAPSHOT_FORBIDDEN_ERROR,
    APP_STORE_CONNECT_READ_FORBIDDEN_ERROR,
    BASE_URL,
    JWT_AUDIENCE,
    JWT_LIFETIME_SECONDS,
    AppStoreConnectAuthError,
    AppStoreConnectHistoryBackfillError,
    AppStoreConnectPermissionError,
    AppStoreConnectReportError,
    AppStoreConnectResumeConfig,
    AppStoreConnectTokenProvider,
    AppStoreConnectUrlError,
    _ensure_report_request,
    _find_analytics_report,
    _flatten_resource,
    _get,
    _normalize_private_key,
    _normalize_report_column,
    _Page,
    _parse_report,
    _ParseFailureCounter,
    _require_api_url,
    _typed_report_value,
    app_store_connect_source,
    check_app_ids,
    check_credentials,
    check_history_snapshot_access,
    get_rows,
    parse_app_ids,
)
from products.warehouse_sources.sources.app_store_connect.history_cursor import AppStoreConnectHistoryCursor
from products.warehouse_sources.sources.app_store_connect.settings import (
    APP_STORE_CONNECT_ENDPOINTS,
    ENDPOINTS,
    SALES_REPORT_LOOKBACK_DAYS,
)
from products.warehouse_sources.sources.app_store_connect.source import AppStoreConnectSource
from products.warehouse_sources.sources.sdk import ResumableSourceManager, SourceCursorManager
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

MODULE = "products.warehouse_sources.sources.app_store_connect.app_store_connect"


def _make_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


PRIVATE_KEY_PEM = _make_pem()


def _driver(vendor_number: str | None = None, app_ids: str | None = None) -> SourceDriver:
    return SourceDriver(
        AppStoreConnectSource(),
        AppStoreConnectSourceConfig(
            issuer_id="issuer",
            key_id="KEY123",
            private_key=PRIVATE_KEY_PEM,
            vendor_number=vendor_number,
            app_ids=app_ids,
        ),
    )


class _FakeManager(ResumableSourceManager[AppStoreConnectResumeConfig]):
    """Minimal stand-in for ResumableSourceManager that records saved state in memory."""

    def __init__(self, state: AppStoreConnectResumeConfig | None = None, persist_on_save: bool = False) -> None:
        self._state = state
        self._persist_on_save = persist_on_save
        self.saved: list[AppStoreConnectResumeConfig] = []
        self.cleared = 0
        self.namespaces: dict[str, _FakeManager] = {}

    def with_namespace(self, namespace: str) -> "_FakeManager":
        if namespace not in self.namespaces:
            self.namespaces[namespace] = _FakeManager(persist_on_save=True)
        return self.namespaces[namespace]

    def can_resume(self) -> bool:
        return self._state is not None

    def load_state(self) -> AppStoreConnectResumeConfig | None:
        return self._state

    def save_state(self, data: AppStoreConnectResumeConfig) -> None:
        if self._persist_on_save:
            self._state = data
        self.saved.append(data)

    def clear_state(self) -> None:
        self._state = None
        self.cleared += 1


class _FakeTokenProvider(AppStoreConnectTokenProvider):
    """Hands out a new token string every time a refresh is forced, so re-mints are observable."""

    def __init__(self) -> None:
        self.calls: list[bool] = []
        self._generation = 0

    def token(self, force_refresh: bool = False) -> str:
        self.calls.append(force_refresh)
        if force_refresh:
            self._generation += 1
        return f"token-{self._generation}"


def _json_response(body: dict[str, Any], status_code: int = 200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.ok = 200 <= status_code < 300
    response.json.return_value = body
    response.text = ""
    return response


def _report_response(tsv: str | None, missing_status_code: int = 404, error_detail: str | None = None) -> MagicMock:
    """A gzipped-TSV report response, or the "no data" status Apple returns for a date with no activity.

    A missing 400 defaults to Apple's misleading "Invalid vendor number specified" body — its wording
    for a subscription-family day with no report yet, not a real credentials failure.
    """
    response = MagicMock()
    if tsv is None:
        response.status_code = missing_status_code
        response.ok = False
        if error_detail is None:
            error_detail = "Invalid vendor number specified" if missing_status_code == 400 else "Not found"
        body = {"errors": [{"status": str(missing_status_code), "detail": error_detail}]}
        response.text = json.dumps(body)
        response.json.return_value = body
        return response
    response.status_code = 200
    response.ok = True
    response.content = gzip.compress(tsv.encode())
    return response


def _http_error_response(status_code: int) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.ok = False
    response.text = ""
    response.raise_for_status.side_effect = requests.HTTPError(f"{status_code} Error", response=response)
    return response


def _resource(resource_type: str, resource_id: str, **attributes: Any) -> dict[str, Any]:
    return {
        "type": resource_type,
        "id": resource_id,
        "attributes": attributes,
        "relationships": {"app": {"links": {"related": "https://example.test"}}},
    }


def _page(
    resources: list[dict[str, Any]],
    next_url: str | None = None,
    included: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"data": resources, "meta": {"paging": {"total": len(resources)}}}
    if next_url:
        body["links"] = {"next": next_url}
    if included is not None:
        body["included"] = included
    return body


class _FakeApi:
    """Routes JSON:API requests by URL to a canned body, recording every (url, params) pair."""

    def __init__(self, bodies: dict[str, dict[str, Any]]) -> None:
        self.bodies = bodies
        self.calls: list[tuple[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> MagicMock:
        self.calls.append((url, kwargs.get("params")))
        if url not in self.bodies:
            raise AssertionError(f"unexpected url {url}")
        return _json_response(self.bodies[url])


class _FakeReportApi:
    """Serves `/v1/salesReports` per requested report date; an unknown date 404s like Apple's does.

    SALES requests are answered apart from the subscription families, because the vendor-number check
    relies on Apple answering them differently: 404 for a known vendor with no data on the date, and
    the vendor-number 400 for one it doesn't know. `sales_status_code` picks which, and `sales_error`
    makes the check itself fail, as it does for a key with no Sales role.
    """

    def __init__(
        self,
        tsv_by_date: dict[str, str],
        missing_status_code: int = 404,
        missing_error_detail: str | None = None,
        sales_status_code: int = 404,
        sales_error: Exception | None = None,
        error_status_by_date: dict[str, int] | None = None,
    ) -> None:
        self.tsv_by_date = tsv_by_date
        self.error_status_by_date = error_status_by_date or {}
        self.missing_status_code = missing_status_code
        self.missing_error_detail = missing_error_detail
        self.sales_status_code = sales_status_code
        self.sales_error = sales_error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> MagicMock:
        params: dict[str, Any] = kwargs.get("params") or {}
        self.calls.append((url, params))
        error_status = self.error_status_by_date.get(params["filter[reportDate]"])
        if error_status is not None:
            return _http_error_response(error_status)
        tsv = self.tsv_by_date.get(params["filter[reportDate]"])
        if params["filter[reportType]"] == "SALES":
            if self.sales_error is not None:
                raise self.sales_error
            return _report_response(tsv, self.sales_status_code)
        return _report_response(tsv, self.missing_status_code, self.missing_error_detail)

    def report_dates(self, report_type: str) -> list[str]:
        return [params["filter[reportDate]"] for _, params in self.calls if params["filter[reportType]"] == report_type]


def _collect(
    endpoint: str,
    api: _FakeApi | _FakeReportApi,
    manager: _FakeManager,
    *,
    vendor_number: str | None = None,
    logger: MagicMock | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    session = MagicMock()
    session.get.side_effect = api.get
    rows: list[dict[str, Any]] = []
    with patch(f"{MODULE}._make_session", return_value=session):
        for batch in get_rows(
            issuer_id="issuer",
            key_id="KEY123",
            private_key=PRIVATE_KEY_PEM,
            vendor_number=vendor_number,
            endpoint=endpoint,
            logger=logger if logger is not None else MagicMock(),
            resumable_source_manager=manager,
            **kwargs,
        ):
            rows.extend(batch)
    return rows


class TestNormalizePrivateKey:
    def test_pem_is_passed_through_unchanged(self) -> None:
        assert _normalize_private_key(f"\n  {PRIVATE_KEY_PEM}  \n") == PRIVATE_KEY_PEM.strip()

    def test_escaped_newlines_are_restored(self) -> None:
        flattened = PRIVATE_KEY_PEM.strip().replace("\n", "\\n")
        assert _normalize_private_key(flattened) == PRIVATE_KEY_PEM.strip()

    def test_bare_base64_body_is_wrapped_in_pem(self) -> None:
        body = "".join(line for line in PRIVATE_KEY_PEM.splitlines() if "-----" not in line)
        rebuilt = _normalize_private_key(body)
        assert rebuilt.startswith("-----BEGIN PRIVATE KEY-----\n")
        assert rebuilt.rstrip().endswith("-----END PRIVATE KEY-----")
        # A wrapped key must still be loadable, otherwise the convenience is a foot-gun.
        serialization.load_pem_private_key(rebuilt.encode(), password=None)

    @parameterized.expand([("empty", ""), ("whitespace", "   \n  ")])
    def test_missing_key_raises(self, _name: str, value: str) -> None:
        with pytest.raises(AppStoreConnectAuthError):
            _normalize_private_key(value)


class TestTokenProvider:
    def test_mints_es256_token_with_key_id_and_apple_claims(self) -> None:
        with time_machine.travel("2026-03-04 10:00:00", tick=False):
            token = AppStoreConnectTokenProvider("issuer-1", "KEY123", PRIVATE_KEY_PEM).token()

        header = jwt.get_unverified_header(token)
        claims = jwt.decode(token, options={"verify_signature": False})
        assert header["alg"] == "ES256"
        assert header["kid"] == "KEY123"
        assert claims["iss"] == "issuer-1"
        assert claims["aud"] == JWT_AUDIENCE
        # Apple rejects a token whose lifetime exceeds 20 minutes.
        assert claims["exp"] - claims["iat"] == JWT_LIFETIME_SECONDS
        assert claims["exp"] - claims["iat"] <= 1200

    def test_token_is_cached_until_it_nears_expiry(self) -> None:
        provider = AppStoreConnectTokenProvider("issuer-1", "KEY123", PRIVATE_KEY_PEM)
        with time_machine.travel("2026-03-04 10:00:00", tick=False) as frozen:
            first = provider.token()
            frozen.shift(60)
            assert provider.token() == first
            # Past the refresh margin the provider mints a fresh token.
            frozen.shift(JWT_LIFETIME_SECONDS)
            assert provider.token() != first

    def test_force_refresh_mints_a_new_token(self) -> None:
        provider = AppStoreConnectTokenProvider("issuer-1", "KEY123", PRIVATE_KEY_PEM)
        with time_machine.travel("2026-03-04 10:00:00", tick=False) as frozen:
            first = provider.token()
            frozen.shift(1)
            assert provider.token(force_refresh=True) != first

    def test_unusable_key_raises_auth_error(self) -> None:
        with pytest.raises(AppStoreConnectAuthError):
            AppStoreConnectTokenProvider("issuer-1", "KEY123", "not-a-key").token()


class TestGet:
    def test_401_forces_one_remint_and_retries(self) -> None:
        session = MagicMock()
        session.get.side_effect = [_json_response({}, status_code=401), _json_response({"data": []})]
        provider = _FakeTokenProvider()

        response = _get(session, f"{BASE_URL}/v1/apps", token_provider=provider, logger=MagicMock())

        assert response.status_code == 200
        assert provider.calls == [False, True]
        assert session.get.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer token-0"
        assert session.get.call_args_list[1].kwargs["headers"]["Authorization"] == "Bearer token-1"

    def test_persistent_401_raises(self) -> None:
        session = MagicMock()
        unauthorized = _json_response({}, status_code=401)
        unauthorized.raise_for_status.side_effect = Exception("401 Client Error: Unauthorized")
        session.get.side_effect = [unauthorized, unauthorized]

        with pytest.raises(Exception, match="401"):
            _get(session, f"{BASE_URL}/v1/apps", token_provider=_FakeTokenProvider(), logger=MagicMock())

    def test_tolerated_status_is_returned_without_raising(self) -> None:
        session = MagicMock()
        missing = _report_response(None)
        session.get.return_value = missing

        response = _get(
            session,
            f"{BASE_URL}/v1/salesReports",
            token_provider=_FakeTokenProvider(),
            logger=MagicMock(),
            tolerate=(404,),
        )

        assert response.status_code == 404
        missing.raise_for_status.assert_not_called()


class TestUrlPinning:
    @parameterized.expand(
        [
            ("base", BASE_URL),
            ("collection", f"{BASE_URL}/v1/apps"),
            ("pagination_cursor", f"{BASE_URL}/v1/apps?cursor=P2&limit=200"),
            ("explicit_default_port", f"https://{BASE_URL.split('//')[1]}:443/v1/apps"),
        ]
    )
    def test_apple_origin_urls_are_allowed(self, _name: str, url: str) -> None:
        assert _require_api_url(url) == url

    @parameterized.expand(
        [
            ("off_host", "https://evil.test/v1/apps"),
            ("look_alike_host", "https://api.appstoreconnect.apple.com.evil.test/v1/apps"),
            ("http_scheme", "http://api.appstoreconnect.apple.com/v1/apps"),
            ("non_default_port", "https://api.appstoreconnect.apple.com:8443/v1/apps"),
            ("scheme_relative", "//evil.test/v1/apps"),
        ]
    )
    def test_non_apple_urls_are_refused(self, _name: str, url: str) -> None:
        # A tampered `links.next` or a poisoned resume cursor could otherwise redirect a token-bearing
        # request off Apple's origin.
        with pytest.raises(AppStoreConnectUrlError):
            _require_api_url(url)

    def test_off_host_pagination_cursor_aborts_the_walk(self) -> None:
        # The pin runs inside `_get`, so an off-host `links.next` fails before the request is dispatched.
        api = _FakeApi(
            {f"{BASE_URL}/v1/apps": _page([_resource("apps", "1")], next_url="https://evil.test/v1/apps?cursor=P2")}
        )

        with pytest.raises(AppStoreConnectUrlError):
            _collect("apps", api, _FakeManager())

    def test_off_host_resume_url_is_refused(self) -> None:
        manager = _FakeManager(AppStoreConnectResumeConfig(next_url="https://evil.test/v1/apps?cursor=P9"))

        with pytest.raises(AppStoreConnectUrlError):
            _collect("apps", _FakeApi({}), manager)

    def test_unexpected_redirect_is_treated_as_a_failure(self) -> None:
        session = MagicMock()
        session.get.return_value = _json_response({}, status_code=302)

        with pytest.raises(AppStoreConnectUrlError):
            _get(session, f"{BASE_URL}/v1/apps", token_provider=_FakeTokenProvider(), logger=MagicMock())


class TestFlattenResource:
    def test_attributes_are_lifted_and_relationships_dropped(self) -> None:
        row = _flatten_resource(_resource("apps", "1234", name="Acme", bundleId="com.acme"))
        assert row == {"id": "1234", "type": "apps", "name": "Acme", "bundleId": "com.acme"}

    def test_missing_attributes_still_yields_identity(self) -> None:
        assert _flatten_resource({"id": "1", "type": "builds"}) == {"id": "1", "type": "builds"}


class TestCollectionEndpoints:
    def test_follows_links_next_until_absent(self) -> None:
        api = _FakeApi(
            {
                f"{BASE_URL}/v1/apps": _page(
                    [_resource("apps", "1", name="One")], next_url=f"{BASE_URL}/v1/apps?cursor=P2"
                ),
                f"{BASE_URL}/v1/apps?cursor=P2": _page([_resource("apps", "2", name="Two")]),
            }
        )
        manager = _FakeManager()

        rows = _collect("apps", api, manager)

        assert [row["id"] for row in rows] == ["1", "2"]
        # Page one carries the request params; the cursor URL is already fully formed, so re-sending
        # them would duplicate limit and cursor.
        assert api.calls[0][1] == {"limit": 200}
        assert api.calls[1][1] is None

    def test_saves_next_url_after_yielding_each_page(self) -> None:
        api = _FakeApi(
            {
                f"{BASE_URL}/v1/apps": _page([_resource("apps", "1")], next_url=f"{BASE_URL}/v1/apps?cursor=P2"),
                f"{BASE_URL}/v1/apps?cursor=P2": _page([_resource("apps", "2")]),
            }
        )
        manager = _FakeManager()

        _collect("apps", api, manager)

        assert [state.next_url for state in manager.saved] == [f"{BASE_URL}/v1/apps?cursor=P2"]

    def test_resumes_from_saved_next_url(self) -> None:
        api = _FakeApi({f"{BASE_URL}/v1/apps?cursor=P9": _page([_resource("apps", "9")])})
        manager = _FakeManager(AppStoreConnectResumeConfig(next_url=f"{BASE_URL}/v1/apps?cursor=P9"))

        rows = _collect("apps", api, manager)

        assert [row["id"] for row in rows] == ["9"]
        assert api.calls == [(f"{BASE_URL}/v1/apps?cursor=P9", None)]

    def test_checkpoint_is_cleared_once_the_walk_completes(self) -> None:
        api = _FakeApi({f"{BASE_URL}/v1/apps": _page([_resource("apps", "1")])})
        manager = _FakeManager()

        _collect("apps", api, manager)

        # A leftover checkpoint would resume a later attempt mid-stream instead of restarting cleanly.
        assert manager.cleared == 1

    def test_documented_sort_is_sent_for_builds(self) -> None:
        api = _FakeApi({f"{BASE_URL}/v1/builds": _page([_resource("builds", "1", version="42")])})

        _collect("builds", api, _FakeManager())

        assert api.calls[0][1] == {"sort": "uploadedDate", "limit": 200}


class TestAppFanoutEndpoints:
    def _api(self) -> _FakeApi:
        return _FakeApi(
            {
                f"{BASE_URL}/v1/apps": _page([_resource("apps", "A1"), _resource("apps", "A2")]),
                f"{BASE_URL}/v1/apps/A1/customerReviews": _page(
                    [_resource("customerReviews", "R1", rating=5)],
                    next_url=f"{BASE_URL}/v1/apps/A1/customerReviews?cursor=P2",
                ),
                f"{BASE_URL}/v1/apps/A1/customerReviews?cursor=P2": _page(
                    [_resource("customerReviews", "R2", rating=4)]
                ),
                f"{BASE_URL}/v1/apps/A2/customerReviews": _page([_resource("customerReviews", "R3", rating=1)]),
            }
        )

    def test_stamps_parent_app_id_on_every_row(self) -> None:
        rows = _collect("customer_reviews", self._api(), _FakeManager())

        assert [(row["app_id"], row["id"]) for row in rows] == [("A1", "R1"), ("A1", "R2"), ("A2", "R3")]

    def test_bookmark_tracks_page_then_advances_to_next_app(self) -> None:
        manager = _FakeManager()

        _collect("customer_reviews", self._api(), manager)

        assert [(state.app_id, state.next_url) for state in manager.saved] == [
            ("A1", f"{BASE_URL}/v1/apps/A1/customerReviews?cursor=P2"),
            ("A2", None),
        ]

    def test_resumes_mid_fanout_without_refetching_earlier_apps(self) -> None:
        api = self._api()
        manager = _FakeManager(
            AppStoreConnectResumeConfig(app_id="A1", next_url=f"{BASE_URL}/v1/apps/A1/customerReviews?cursor=P2")
        )

        rows = _collect("customer_reviews", api, manager)

        assert [(row["app_id"], row["id"]) for row in rows] == [("A1", "R2"), ("A2", "R3")]
        assert f"{BASE_URL}/v1/apps/A1/customerReviews" not in [url for url, _ in api.calls]

    def test_stale_bookmark_restarts_the_fanout(self) -> None:
        manager = _FakeManager(AppStoreConnectResumeConfig(app_id="DELETED", next_url="https://stale.test"))

        rows = _collect("customer_reviews", self._api(), manager)

        assert [row["id"] for row in rows] == ["R1", "R2", "R3"]


def _overview(*versions: tuple[str, float]) -> dict[str, Any]:
    return {
        "version": "1.0",
        "appMetadata": {"bundleId": "com.example.app", "appId": "A1", "latestVersion": "2.0", "platform": "IOS"},
        "insights": {"regressions": [{"metric": "launchTime"}]},
        "categories": [
            {
                "identifier": "launch",
                "displayName": "Launch Time",
                "sections": [
                    {
                        "identifier": "launchTime",
                        "displayName": "Time to first draw",
                        "unit": {"identifier": "ms", "displayName": "Milliseconds"},
                        "datasets": [
                            {
                                "filterCriteria": {"percentile": "p50", "device": "all_iPhones"},
                                "points": [{"version": version, "value": value} for version, value in versions],
                                "recommendedMetricGoal": {"value": 400, "detail": "Under 400 ms"},
                            }
                        ],
                    }
                ],
            }
        ],
    }


class _FakeOverviewApi(_FakeApi):
    """Serves overview documents per app; an app with no document 404s."""

    def __init__(self, bodies: dict[str, dict[str, Any]]) -> None:
        super().__init__(bodies)
        self.accepts: list[str] = []

    def get(self, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/performanceOverviews"):
            self.calls.append((url, kwargs.get("params")))
            self.accepts.append(kwargs["headers"]["Accept"])
            if url not in self.bodies:
                return _json_response({"errors": [{"status": "404"}]}, status_code=404)
            return _json_response(self.bodies[url])
        return super().get(url, **kwargs)


class TestPerformanceOverviews:
    def _api(self) -> _FakeOverviewApi:
        return _FakeOverviewApi(
            {
                f"{BASE_URL}/v1/apps": _page(
                    [_resource("apps", "A1"), _resource("apps", "A2"), _resource("apps", "A3")]
                ),
                f"{BASE_URL}/v1/apps/A1/performanceOverviews": _overview(("1.0", 512.5), ("2.0", 380.0)),
                f"{BASE_URL}/v1/apps/A3/performanceOverviews": _overview(("3.1", 290.0)),
            }
        )

    def test_flattens_metric_points_and_skips_an_app_without_an_overview(self) -> None:
        api = self._api()

        rows = _collect("performance_overviews", api, _FakeManager())

        assert [(row["app_id"], row["version"], row["value"]) for row in rows] == [
            ("A1", "1.0", 512.5),
            ("A1", "2.0", 380.0),
            ("A3", "3.1", 290.0),
        ]
        assert rows[0] == {
            "app_id": "A1",
            "bundle_id": "com.example.app",
            "platform": "IOS",
            "latest_version": "2.0",
            "category": "launch",
            "category_name": "Launch Time",
            "metric": "launchTime",
            "metric_name": "Time to first draw",
            "unit": "ms",
            "unit_name": "Milliseconds",
            "percentile": "p50",
            "device": "all_iPhones",
            "device_marketing_name": None,
            "version": "1.0",
            "value": 512.5,
            "error_margin": None,
            "breakdown_value": None,
            "breakdown_subsystem": None,
            "recommended_goal_value": 400,
            "recommended_goal_detail": "Under 400 ms",
        }
        assert set(api.accepts) == {"application/vnd.apple.xcode-overview+json"}

    @parameterized.expand(
        [
            ("bookmarked_app_still_listed", "A3"),
            ("bookmarked_app_no_longer_listed", "A25"),
        ]
    )
    def test_bookmarks_the_next_app_and_resumes_without_refetching_earlier_apps(
        self, _name: str, bookmark: str
    ) -> None:
        manager = _FakeManager()
        _collect("performance_overviews", self._api(), manager)
        assert [state.app_id for state in manager.saved] == ["A2", "A3"]

        api = self._api()
        rows = _collect("performance_overviews", api, _FakeManager(AppStoreConnectResumeConfig(app_id=bookmark)))

        assert [row["app_id"] for row in rows] == ["A3"]
        assert [url for url, _ in api.calls if url.endswith("/performanceOverviews")] == [
            f"{BASE_URL}/v1/apps/A3/performanceOverviews"
        ]


class TestCheckAppIds:
    def _message(self, app_ids: str | None, apps: list[dict[str, Any]]) -> tuple[str | None, _FakeApi]:
        api = _FakeApi({f"{BASE_URL}/v1/apps": _page(apps)})
        session = MagicMock()
        session.get.side_effect = api.get
        with patch(f"{MODULE}._make_session", return_value=session):
            return check_app_ids("issuer", "KEY123", PRIVATE_KEY_PEM, app_ids), api

    def test_a_readable_filter_saves(self) -> None:
        message, _ = self._message("A1", [_resource("apps", "A1", name="Acme")])

        assert message is None

    def test_an_unset_filter_never_lists_apps(self) -> None:
        message, api = self._message(None, [_resource("apps", "A1", name="Acme")])

        assert message is None
        assert api.calls == []

    @parameterized.expand(
        [
            ("readable_apps_are_named", 1, "It can read: App 0 (A0)."),
            ("a_long_account_is_truncated", 12, "and 2 more"),
        ]
    )
    def test_the_message_lists_the_apps_the_key_can_read(self, _name: str, app_count: int, expected: str) -> None:
        apps = [_resource("apps", f"A{index}", name=f"App {index}") for index in range(app_count)]

        message, _ = self._message("MISSING", apps)

        assert message is not None
        assert "cannot read these app IDs: MISSING" in message
        assert expected in message

    def test_an_app_without_a_name_falls_back_to_its_id(self) -> None:
        message, _ = self._message("MISSING", [_resource("apps", "A1")])

        assert message is not None and "It can read: A1." in message

    def test_a_key_that_reaches_no_app_says_so(self) -> None:
        message, _ = self._message("MISSING", [])

        assert message is not None and "cannot read any app in this account" in message


class TestAppIdFilter:
    def _api(self) -> _FakeApi:
        return _FakeApi(
            {
                f"{BASE_URL}/v1/apps": _page([_resource("apps", "A1"), _resource("apps", "A2")]),
                f"{BASE_URL}/v1/apps/A1/customerReviews": _page([_resource("customerReviews", "R1", rating=5)]),
                f"{BASE_URL}/v1/apps/A2/customerReviews": _page([_resource("customerReviews", "R3", rating=1)]),
            }
        )

    @parameterized.expand(
        [
            ("unset", None, frozenset()),
            ("blank", "   ", frozenset()),
            ("single", "A1", frozenset({"A1"})),
            ("comma_separated", "A1,A2", frozenset({"A1", "A2"})),
            ("comma_and_space_separated", " A1 , A2 ", frozenset({"A1", "A2"})),
            ("trailing_comma", "A1,", frozenset({"A1"})),
        ]
    )
    def test_parses_the_filter_field(self, _name: str, raw: str | None, expected: frozenset[str]) -> None:
        assert parse_app_ids(raw) == expected

    def test_fanout_visits_only_the_selected_apps(self) -> None:
        api = self._api()

        rows = _collect("customer_reviews", api, _FakeManager(), app_ids="A1")

        assert [(row["app_id"], row["id"]) for row in rows] == [("A1", "R1")]
        assert f"{BASE_URL}/v1/apps/A2/customerReviews" not in [url for url, _ in api.calls]

    def test_blank_filter_still_visits_every_app(self) -> None:
        rows = _collect("customer_reviews", self._api(), _FakeManager(), app_ids="")

        assert [row["app_id"] for row in rows] == ["A1", "A2"]

    def test_apps_table_drops_the_unselected_apps(self) -> None:
        rows = _collect("apps", self._api(), _FakeManager(), app_ids="A2")

        assert [row["id"] for row in rows] == ["A2"]

    def test_apps_table_fails_rather_than_replacing_itself_with_nothing(self) -> None:
        # A full refresh that finishes with no rows leaves an empty table behind, so an app the key
        # lost access to after setup would silently erase the synced inventory.
        with pytest.raises(ValueError, match="match an app this API key can read"):
            _collect("apps", self._api(), _FakeManager(), app_ids="A9")

    def test_filter_matching_no_app_fails_with_the_curated_message(self) -> None:
        with pytest.raises(ValueError, match="match an app this API key can read"):
            _collect("customer_reviews", self._api(), _FakeManager(), app_ids="A9")

    def test_unreadable_id_is_warned_about_while_the_readable_ones_sync(self) -> None:
        logger = MagicMock()

        rows = _collect("customer_reviews", self._api(), _FakeManager(), logger=logger, app_ids="A1,A9")

        assert [row["app_id"] for row in rows] == ["A1"]
        assert "A9" in logger.warning.call_args[0][0]


def _responded_review(review_id: str, response_id: str) -> dict[str, Any]:
    review = _resource("customerReviews", review_id, rating=5)
    review["relationships"]["response"] = {"data": {"type": "customerReviewResponses", "id": response_id}}
    return review


class TestReviewResponses:
    def _api(self) -> _FakeApi:
        reviews_url = f"{BASE_URL}/v1/apps/A1/customerReviews"
        return _FakeApi(
            {
                f"{BASE_URL}/v1/apps": _page([_resource("apps", "A1")]),
                reviews_url: _page(
                    [_responded_review("R1", "RESP1"), _responded_review("R2", "RESP2")],
                    included=[
                        _resource("customerReviewResponses", "RESP1", responseBody="thanks!", state="PUBLISHED"),
                        _resource("customerReviewResponses", "RESP2", responseBody="sorry!", state="PUBLISHED"),
                        # An included resource of another type (e.g. a review territory)
                        # must not leak into the responses table.
                        _resource("territories", "USA", currency="USD"),
                    ],
                ),
            }
        )

    def test_rows_come_from_included_responses_with_review_and_app_ids(self) -> None:
        rows = _collect("review_responses", self._api(), _FakeManager())

        assert [(row["app_id"], row["id"], row["review_id"], row["responseBody"]) for row in rows] == [
            ("A1", "RESP1", "R1", "thanks!"),
            ("A1", "RESP2", "R2", "sorry!"),
        ]

    def test_walk_requests_only_reviews_with_published_responses(self) -> None:
        # Dropping the include param loses every row; dropping the exists filter pages
        # through the full review history (mostly unresponded) on every sync.
        api = self._api()
        _collect("review_responses", api, _FakeManager())

        reviews_params = next(params for url, params in api.calls if url.endswith("/v1/apps/A1/customerReviews"))
        assert reviews_params["include"] == "response"
        assert reviews_params["exists[publishedResponse]"] == "true"

    def test_source_response_is_unpartitioned(self) -> None:
        # The only timestamp on a response is lastModifiedDate, which changes on edit;
        # partitioning on it would move rows between partitions.
        response = app_store_connect_source(
            issuer_id="issuer",
            key_id="KEY123",
            private_key=PRIVATE_KEY_PEM,
            vendor_number=None,
            endpoint="review_responses",
            logger=MagicMock(),
            resumable_source_manager=_FakeManager(),
        )
        assert response.primary_keys == ["app_id", "id"]
        assert response.partition_mode is None
        assert response.partition_keys is None


class TestJsonApiDateTimeColumns:
    def test_iso_datetime_attributes_become_utc_datetimes(self) -> None:
        api = _FakeApi(
            {
                f"{BASE_URL}/v1/betaGroups": _page(
                    [
                        _resource("betaGroups", "1", name="Zulu", createdDate="2026-03-04T10:00:00Z"),
                        _resource("betaGroups", "2", name="Offset", createdDate="2026-03-04T12:30:00+02:00"),
                        _resource("betaGroups", "3", name="Fractional", createdDate="2026-03-04T10:00:00.123456-05:00"),
                    ]
                )
            }
        )

        rows = _collect("beta_groups", api, _FakeManager())

        # Apple emits varying local offsets; normalizing to UTC keeps one column in one zone.
        assert [row["createdDate"] for row in rows] == [
            datetime(2026, 3, 4, 10, 0, tzinfo=UTC),
            datetime(2026, 3, 4, 10, 30, tzinfo=UTC),
            datetime(2026, 3, 4, 15, 0, 0, 123456, tzinfo=UTC),
        ]
        assert [row["name"] for row in rows] == ["Zulu", "Offset", "Fractional"]

    def test_unparseable_datetime_is_nulled_rather_than_failing_the_sync(self) -> None:
        api = _FakeApi({f"{BASE_URL}/v1/betaGroups": _page([_resource("betaGroups", "1", createdDate="last Tuesday")])})

        rows = _collect("beta_groups", api, _FakeManager())

        assert rows[0]["createdDate"] is None
        assert rows[0]["id"] == "1"


APPS_URL = f"{BASE_URL}/v1/apps"
REQUESTS_URL = f"{BASE_URL}/v1/apps/A1/analyticsReportRequests"
CREATE_REQUEST_URL = f"{BASE_URL}/v1/analyticsReportRequests"
REPORTS_URL = f"{BASE_URL}/v1/analyticsReportRequests/REQ1/reports"
INSTANCES_URL = f"{BASE_URL}/v1/analyticsReports/REP1/instances"
SNAPSHOT_REPORTS_URL = f"{BASE_URL}/v1/analyticsReportRequests/REQS1/reports"
SNAPSHOT_INSTANCES_URL = f"{BASE_URL}/v1/analyticsReports/REPS1/instances"


def _segments_url(instance_id: str) -> str:
    return f"{BASE_URL}/v1/analyticsReportInstances/{instance_id}/segments"


def _gzip_csv(text: str) -> bytes:
    return gzip.compress(text.encode())


def _segment_response(content: bytes) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.ok = True
    response.iter_content.side_effect = lambda chunk_size: iter([content])
    return response


def _instance(instance_id: str, processing_date: str) -> dict[str, Any]:
    return _resource("analyticsReportInstances", instance_id, granularity="DAILY", processingDate=processing_date)


def _segment(segment_id: str, url: str, payload: bytes) -> dict[str, Any]:
    return _resource(
        "analyticsReportSegments",
        segment_id,
        checksum=hashlib.md5(payload).hexdigest(),
        sizeInBytes=len(payload),
        url=url,
    )


class _FakeAnalyticsApi(_FakeApi):
    """Extends _FakeApi with POST recording and presigned segment downloads served by URL."""

    def __init__(
        self,
        bodies: dict[str, dict[str, Any]],
        segment_payloads: dict[str, bytes] | None = None,
        forbidden_access_types: tuple[str, ...] = (),
    ) -> None:
        super().__init__(bodies)
        self.segment_payloads = segment_payloads or {}
        self.forbidden_access_types = forbidden_access_types
        self.posts: list[tuple[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> MagicMock:
        if url in self.segment_payloads:
            self.calls.append((url, None))
            return _segment_response(self.segment_payloads[url])
        return super().get(url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> MagicMock:
        payload = kwargs["json"]
        self.posts.append((url, payload))
        access_type = payload["data"]["attributes"]["accessType"]
        if access_type in self.forbidden_access_types:
            return _json_response(
                {"errors": [{"code": "FORBIDDEN_ERROR", "detail": "Admin role required"}]}, status_code=403
            )
        body = {
            "data": {
                "type": "analyticsReportRequests",
                "id": f"REQ-NEW-{access_type}",
                "attributes": {"accessType": access_type},
            }
        }
        return _json_response(body, status_code=201)


def _analytics_api(
    *,
    requests_page: list[dict[str, Any]] | None = None,
    reports: list[dict[str, Any]] | None = None,
    instances: list[dict[str, Any]] | None = None,
    snapshot_requests_page: list[dict[str, Any]] | None = None,
    snapshot_reports: list[dict[str, Any]] | None = None,
    snapshot_instances: list[dict[str, Any]] | None = None,
    segments_by_instance: dict[str, list[dict[str, Any]]] | None = None,
    segment_payloads: dict[str, bytes] | None = None,
    forbidden_access_types: tuple[str, ...] = (),
) -> _FakeAnalyticsApi:
    # The default snapshot topology is a fulfilled request whose reports don't include the
    # synced one, so tests about the ongoing stream keep their exact pre-snapshot behavior.
    snapshot_requests = (
        snapshot_requests_page
        if snapshot_requests_page is not None
        else [_resource("analyticsReportRequests", "REQS1", accessType="ONE_TIME_SNAPSHOT")]
    )
    bodies = {
        APPS_URL: _page([_resource("apps", "A1")]),
        REQUESTS_URL: _page(
            (
                requests_page
                if requests_page is not None
                else [_resource("analyticsReportRequests", "REQ1", accessType="ONGOING", stoppedDueToInactivity=False)]
            )
            + snapshot_requests
        ),
        REPORTS_URL: _page(
            reports
            if reports is not None
            else [_resource("analyticsReports", "REP1", name="App Sessions Standard", category="APP_USAGE")]
        ),
        INSTANCES_URL: _page(instances if instances is not None else []),
        SNAPSHOT_REPORTS_URL: _page(
            snapshot_reports
            if snapshot_reports is not None
            else [_resource("analyticsReports", "REPX", name="Some Other Report", category="APP_USAGE")]
        ),
        SNAPSHOT_INSTANCES_URL: _page(snapshot_instances if snapshot_instances is not None else []),
    }
    for instance_id, segment_resources in (segments_by_instance or {}).items():
        bodies[_segments_url(instance_id)] = _page(segment_resources)
    return _FakeAnalyticsApi(bodies, segment_payloads=segment_payloads, forbidden_access_types=forbidden_access_types)


def _collect_analytics(
    api: _FakeAnalyticsApi,
    manager: _FakeManager,
    endpoint: str = "analytics_app_sessions",
    **kwargs: Any,
) -> list[dict[str, Any]]:
    session = MagicMock()
    session.get.side_effect = api.get
    session.post.side_effect = api.post
    rows: list[dict[str, Any]] = []
    with (
        patch(f"{MODULE}._make_session", return_value=session),
        patch(f"{MODULE}._make_segment_download_session", return_value=session),
    ):
        for batch in get_rows(
            issuer_id="issuer",
            key_id="KEY123",
            private_key=PRIVATE_KEY_PEM,
            vendor_number=None,
            endpoint=endpoint,
            logger=MagicMock(),
            resumable_source_manager=manager,
            **kwargs,
        ):
            rows.extend(batch)
    return rows


class TestAnalyticsReportStreams:
    def test_a_report_request_is_started_only_on_a_selected_app(self) -> None:
        api = _FakeAnalyticsApi(
            {
                APPS_URL: _page([_resource("apps", "A1"), _resource("apps", "A2")]),
                REQUESTS_URL: _page([]),
                f"{BASE_URL}/v1/apps/A2/analyticsReportRequests": _page([]),
            }
        )

        _collect_analytics(api, _FakeManager(), app_ids="A1")

        # The report requests are this source's only writes to the customer's account, so an
        # unselected app must receive none of them.
        assert {post[1]["data"]["relationships"]["app"]["data"]["id"] for post in api.posts} == {"A1"}
        assert f"{BASE_URL}/v1/apps/A2/analyticsReportRequests" not in [url for url, _ in api.calls]

    def test_full_chain_parses_daily_instances_into_keyed_rows(self) -> None:
        segment_1 = _gzip_csv("Date,App Name,App Apple Identifier,Sessions\n2026-07-31,Example,123,5\n")
        segment_2 = _gzip_csv("Date,App Name,App Apple Identifier,Sessions\n2026-08-01,Example,123,7\n")
        segment_3 = _gzip_csv("Date,App Name,App Apple Identifier,Sessions\n2026-08-02,Example,123,2\n")
        api = _analytics_api(
            # Listed newest-first on purpose: the walk must process oldest-first anyway.
            instances=[_instance("I2", "2026-08-02"), _instance("I1", "2026-08-01")],
            segments_by_instance={
                "I1": [
                    _segment("S1a", "https://reports.example.s3.amazonaws.com/1a", segment_1),
                    _segment("S1b", "https://reports.example.s3.amazonaws.com/1b", segment_2),
                ],
                "I2": [_segment("S2", "https://reports.example.s3.amazonaws.com/2", segment_3)],
            },
            segment_payloads={
                "https://reports.example.s3.amazonaws.com/1a": segment_1,
                "https://reports.example.s3.amazonaws.com/1b": segment_2,
                "https://reports.example.s3.amazonaws.com/2": segment_3,
            },
        )
        manager = _FakeManager()

        rows = _collect_analytics(api, manager)

        # _line continues across an instance's segments; a restart per segment would give two
        # rows the same merge key and lose one of them.
        assert [(row["app_id"], row["processing_date"], row["_line"], row["sessions"]) for row in rows] == [
            ("A1", date(2026, 8, 1), 1, 5),
            ("A1", date(2026, 8, 1), 2, 7),
            ("A1", date(2026, 8, 2), 1, 2),
        ]
        assert rows[0]["app_apple_identifier"] == "123"
        assert api.posts == []

        params_by_url = dict(api.calls)
        # One unfiltered listing serves both the ongoing and snapshot ensures; the split happens
        # client-side on the accessType attribute, so a server-side filter can't hide either kind.
        assert "filter[accessType]" not in (params_by_url[REQUESTS_URL] or {})
        assert params_by_url[REPORTS_URL]["filter[category]"] == "APP_USAGE"
        assert params_by_url[INSTANCES_URL]["filter[granularity]"] == "DAILY"

        assert [(state.app_id, state.processing_date) for state in manager.saved] == [
            (None, "2026-08-02"),
            (None, "2026-08-03"),
        ]

    def test_missing_requests_create_ongoing_and_snapshot_and_the_app_is_skipped_this_run(self) -> None:
        api = _analytics_api(requests_page=[], snapshot_requests_page=[])

        rows = _collect_analytics(api, _FakeManager())

        assert rows == []
        # A first sync has to open both streams: the ongoing request for the daily feed, and the
        # one-time snapshot request for history older than the connection date.
        assert [url for url, _ in api.posts] == [CREATE_REQUEST_URL, CREATE_REQUEST_URL]
        access_types = [payload["data"]["attributes"]["accessType"] for _, payload in api.posts]
        assert access_types == ["ONGOING", "ONE_TIME_SNAPSHOT"]
        for _, payload in api.posts:
            assert payload["data"]["relationships"]["app"]["data"] == {"type": "apps", "id": "A1"}
        # First reports generate in 1-2 days, so nothing further is polled for this app.
        assert REPORTS_URL not in [url for url, _ in api.calls]

    def test_request_stopped_due_to_inactivity_does_not_count_as_active(self) -> None:
        # The page also carries the snapshot request, so a stopped ONGOING request must be
        # recognized by its attributes rather than by being the only resource listed.
        api = _analytics_api(
            requests_page=[
                _resource("analyticsReportRequests", "REQ1", accessType="ONGOING", stoppedDueToInactivity=True)
            ]
        )

        _collect_analytics(api, _FakeManager())

        assert [payload["data"]["attributes"]["accessType"] for _, payload in api.posts] == ["ONGOING"]

    def test_incremental_walk_reads_from_the_watermark_day_inclusive(self) -> None:
        payload = _gzip_csv("Date,Sessions\n2026-08-02,5\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I2", "2026-08-02")],
            segments_by_instance={"I2": [_segment("S2", "https://r.s3.amazonaws.com/2", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/2": payload},
        )

        rows = _collect_analytics(
            api,
            _FakeManager(),
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 8, 2),
        )

        assert [row["processing_date"] for row in rows] == [date(2026, 8, 2)]
        assert _segments_url("I1") not in [url for url, _ in api.calls]

    def test_resume_bookmark_floors_the_walk(self) -> None:
        payload = _gzip_csv("Date,Sessions\n2026-08-02,5\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I2", "2026-08-02")],
            segments_by_instance={"I2": [_segment("S2", "https://r.s3.amazonaws.com/2", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/2": payload},
        )
        manager = _FakeManager(AppStoreConnectResumeConfig(processing_date="2026-08-02"))

        rows = _collect_analytics(api, manager)

        assert [row["processing_date"] for row in rows] == [date(2026, 8, 2)]
        assert _segments_url("I1") not in [url for url, _ in api.calls]

    def test_unavailable_report_degrades_the_table_without_failing(self) -> None:
        api = _analytics_api(
            reports=[_resource("analyticsReports", "REPX", name="Some Other Report", category="APP_USAGE")]
        )

        assert _collect_analytics(api, _FakeManager()) == []

    def test_instance_without_segments_stops_the_walk_at_that_date(self) -> None:
        # Emitting a later date past a not-ready gap would let the table watermark advance
        # beyond data that never landed.
        payload = _gzip_csv("Date,Sessions\n2026-08-02,5\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I2", "2026-08-02")],
            segments_by_instance={"I1": [], "I2": [_segment("S2", "https://r.s3.amazonaws.com/2", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/2": payload},
        )
        manager = _FakeManager()

        rows = _collect_analytics(api, manager)

        assert rows == []
        assert _segments_url("I2") not in [url for url, _ in api.calls]
        assert manager.saved[-1].processing_date == "2026-08-01"

    def test_checksum_mismatch_is_not_fatal(self) -> None:
        # The checksum algorithm is undocumented; a wrong guess must degrade to a warning,
        # not brick the table on every segment forever.
        payload = _gzip_csv("Date,Sessions\n2026-08-01,5\n")
        segment = _resource(
            "analyticsReportSegments",
            "S1",
            checksum="0000",
            sizeInBytes=len(payload),
            url="https://r.s3.amazonaws.com/1",
        )
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            segments_by_instance={"I1": [segment]},
            segment_payloads={"https://r.s3.amazonaws.com/1": payload},
        )

        assert len(_collect_analytics(api, _FakeManager())) == 1

    def test_off_host_segment_url_is_refused(self) -> None:
        payload = _gzip_csv("Date,Sessions\n2026-08-01,5\n")
        segment = _segment("S1", "https://attacker.example/steal", payload)
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            segments_by_instance={"I1": [segment]},
            segment_payloads={"https://attacker.example/steal": payload},
        )

        with pytest.raises(AppStoreConnectUrlError):
            _collect_analytics(api, _FakeManager())

    def test_tab_delimited_segments_parse_too(self) -> None:
        # Apple names the objects .csv.gz but its docs never state the delimiter, so both
        # must parse.
        payload = _gzip_csv("Date\tSessions\n2026-08-01\t5\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/1": payload},
        )

        rows = _collect_analytics(api, _FakeManager())

        assert [(row["date"], row["sessions"]) for row in rows] == [(date(2026, 8, 1), 5)]

    def test_per_run_instance_cap_saves_a_resumable_bookmark(self) -> None:
        payload = _gzip_csv("Date,Sessions\n2026-08-01,5\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I2", "2026-08-02")],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/1": payload},
        )
        manager = _FakeManager()

        with patch(f"{MODULE}.ANALYTICS_MAX_INSTANCES_PER_RUN", 1):
            rows = _collect_analytics(api, manager)

        assert [row["processing_date"] for row in rows] == [date(2026, 8, 1)]
        assert manager.saved[-1].processing_date == "2026-08-02"

    def test_dates_walk_in_order_across_apps(self) -> None:
        # App-major order would yield app A1's newest dates before app A2's older ones, and
        # the per-batch ascending watermark checkpoint would then skip A2's backlog after a
        # crash. Date-major order is what makes the checkpoint safe.
        seg_1 = _gzip_csv("Date,Sessions\n2026-08-01,1\n")
        seg_2 = _gzip_csv("Date,Sessions\n2026-08-02,2\n")
        seg_3 = _gzip_csv("Date,Sessions\n2026-08-03,3\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I3", "2026-08-03")],
            segments_by_instance={
                "I1": [_segment("S1", "https://r.s3.amazonaws.com/1", seg_1)],
                "I2": [_segment("S2", "https://r.s3.amazonaws.com/2", seg_2)],
                "I3": [_segment("S3", "https://r.s3.amazonaws.com/3", seg_3)],
            },
            segment_payloads={
                "https://r.s3.amazonaws.com/1": seg_1,
                "https://r.s3.amazonaws.com/2": seg_2,
                "https://r.s3.amazonaws.com/3": seg_3,
            },
        )
        api.bodies[APPS_URL] = _page([_resource("apps", "A1"), _resource("apps", "A2")])
        api.bodies[f"{BASE_URL}/v1/apps/A2/analyticsReportRequests"] = _page(
            [_resource("analyticsReportRequests", "REQ2", accessType="ONGOING", stoppedDueToInactivity=False)]
        )
        api.bodies[f"{BASE_URL}/v1/analyticsReportRequests/REQ2/reports"] = _page(
            [_resource("analyticsReports", "REP2", name="App Sessions Standard", category="APP_USAGE")]
        )
        api.bodies[f"{BASE_URL}/v1/analyticsReports/REP2/instances"] = _page([_instance("I2", "2026-08-02")])

        rows = _collect_analytics(api, _FakeManager())

        assert [(row["app_id"], row["processing_date"]) for row in rows] == [
            ("A1", date(2026, 8, 1)),
            ("A2", date(2026, 8, 2)),
            ("A1", date(2026, 8, 3)),
        ]

    def test_columns_are_typed_by_name_and_attribution_columns_stay_text(self) -> None:
        # Typing is column-name-driven rather than per-endpoint: Apple publishes Standard and
        # Detailed variants of each report with differing column sets, so any stream carrying a
        # known date or metric column gets it typed, while the Detailed-only attribution columns
        # (campaign, page_title, source_info) stay text by omission from the mapping.
        payload = _gzip_csv(
            "Date,App Name,App Download Date,Campaign,Page Title,Source Info,"
            "Sessions,Total Session Duration,Unique Devices\n"
            "2026-08-01,Example,2026-07-15,summer-launch,Alternate page,com.example.social,5,321.5,4\n"
        )
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/1": payload},
        )

        row = _collect_analytics(api, _FakeManager())[0]

        assert row["processing_date"] == date(2026, 8, 1)
        assert row["date"] == date(2026, 8, 1)
        assert row["app_download_date"] == date(2026, 7, 15)
        assert row["sessions"] == 5 and isinstance(row["sessions"], int)
        assert row["total_session_duration"] == 321.5
        assert row["unique_devices"] == 4
        assert (row["campaign"], row["page_title"], row["source_info"]) == (
            "summer-launch",
            "Alternate page",
            "com.example.social",
        )
        assert row["app_name"] == "Example"

    def test_detailed_stream_syncs_rows_with_the_attribution_columns(self) -> None:
        payload = _gzip_csv(
            "Date,App Name,App Apple Identifier,Source Type,Source Info,Campaign,Page Type,Page Title,Sessions\n"
            "2026-08-01,Example,123,App referrer,com.example.social,summer-launch,Product page,Alternate page,5\n"
        )
        api = _analytics_api(
            reports=[_resource("analyticsReports", "REP1", name="App Sessions Detailed", category="APP_USAGE")],
            instances=[_instance("I1", "2026-08-01")],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/1": payload},
        )

        rows = _collect_analytics(api, _FakeManager(), endpoint="analytics_app_sessions_detailed")

        # The attribution headers exist only in Detailed files and must land as the three
        # documented snake_case columns. Metric columns are typed by name in every variant.
        assert [(row["campaign"], row["page_title"], row["source_info"], row["sessions"]) for row in rows] == [
            ("summer-launch", "Alternate page", "com.example.social", 5)
        ]

    def test_analytics_source_response_checkpoints_ascending(self) -> None:
        response = _driver().run("analytics_app_sessions", []).response
        assert response is not None
        assert response.primary_keys == ["app_id", "processing_date", "_line"]
        assert response.partition_keys == ["processing_date"]
        # The walk is date-major across apps, so ascending per-batch checkpoints are safe.
        assert response.sort_mode == "asc"


_SNAPSHOT_READY_REPORTS = [_resource("analyticsReports", "REPS1", name="App Sessions Standard", category="APP_USAGE")]


def _history_manager(cursor: AppStoreConnectHistoryCursor | None) -> SourceCursorManager[AppStoreConnectHistoryCursor]:
    return SourceCursorManager(AppStoreConnectHistoryCursor, cursor, AppStoreConnectSource())


class TestCheckHistorySnapshotAccess:
    @parameterized.expand(
        [
            (
                "ready_snapshot",
                {"snapshot_reports": _SNAPSHOT_READY_REPORTS, "snapshot_instances": [_instance("IS1", "2026-07-01")]},
                (),
                None,
                [],
            ),
            ("never_requested", {"snapshot_requests_page": []}, (), None, ["ONE_TIME_SNAPSHOT"]),
            (
                "never_requested_without_admin",
                {"snapshot_requests_page": []},
                ("ONE_TIME_SNAPSHOT",),
                APP_STORE_CONNECT_HISTORY_SNAPSHOT_FORBIDDEN_ERROR,
                ["ONE_TIME_SNAPSHOT"],
            ),
            (
                "expired_without_admin",
                {"snapshot_reports": _SNAPSHOT_READY_REPORTS, "snapshot_instances": []},
                ("ONE_TIME_SNAPSHOT",),
                APP_STORE_CONNECT_HISTORY_SNAPSHOT_FORBIDDEN_ERROR,
                ["ONE_TIME_SNAPSHOT"],
            ),
        ]
    )
    def test_the_key_must_be_able_to_obtain_the_snapshot(
        self,
        _name: str,
        topology: dict[str, Any],
        forbidden_access_types: tuple[str, ...],
        expected: str | None,
        expected_posts: list[str],
    ) -> None:
        api = _analytics_api(forbidden_access_types=forbidden_access_types, **topology)
        session = MagicMock()
        session.get.side_effect = api.get
        session.post.side_effect = api.post

        with patch(f"{MODULE}._make_session", return_value=session):
            result = check_history_snapshot_access("issuer", "KEY123", PRIVATE_KEY_PEM, None, "analytics_app_sessions")

        assert result == expected
        assert [payload["data"]["attributes"]["accessType"] for _, payload in api.posts] == expected_posts


class TestAnalyticsSnapshotBackfill:
    def _ready_api(self) -> _FakeAnalyticsApi:
        """Two ongoing daily instances plus a fulfilled snapshot processed on the same day as the
        newest ongoing instance — the collision- and overlap-prone topology."""
        ongoing_1 = _gzip_csv("Date,Sessions\n2026-07-30,5\n")
        ongoing_2 = _gzip_csv("Date,Sessions\n2026-07-31,7\n")
        snapshot = _gzip_csv("Date,Sessions\n2024-06-01,3\n2026-07-15,4\n2026-08-01,9\n")
        return _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I2", "2026-08-02")],
            snapshot_reports=_SNAPSHOT_READY_REPORTS,
            snapshot_instances=[_instance("IS1", "2026-08-02")],
            segments_by_instance={
                "I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", ongoing_1)],
                "I2": [_segment("S2", "https://r.s3.amazonaws.com/o2", ongoing_2)],
                "IS1": [_segment("SS1", "https://r.s3.amazonaws.com/s1", snapshot)],
            },
            segment_payloads={
                "https://r.s3.amazonaws.com/o1": ongoing_1,
                "https://r.s3.amazonaws.com/o2": ongoing_2,
                "https://r.s3.amazonaws.com/s1": snapshot,
            },
        )

    def test_snapshot_history_lands_behind_the_ongoing_window(self) -> None:
        api = self._ready_api()

        rows = _collect_analytics(api, _FakeManager())

        # Snapshot rows ride the snapshot instance's processing date with negative line numbers,
        # so they can't collide with the ongoing instance processed the same day; and only report
        # dates older than the earliest ongoing instance are kept — later dates belong to the
        # ongoing stream, which is what keeps one report date from landing from both streams.
        assert [(row["app_id"], row["processing_date"], row["_line"], row["date"]) for row in rows] == [
            ("A1", date(2026, 8, 1), 1, date(2026, 7, 30)),
            ("A1", date(2026, 8, 2), 1, date(2026, 7, 31)),
            ("A1", date(2026, 8, 2), -1, date(2024, 6, 1)),
            ("A1", date(2026, 8, 2), -2, date(2026, 7, 15)),
        ]
        # The fulfilled snapshot request is reused, never re-created.
        assert api.posts == []

    def test_download_relists_segments_the_readiness_probe_already_saw(self) -> None:
        # Apple's segment URLs are presigned and expire minutes after being listed. A backlog
        # large enough that the readiness probe (which walks every date up front) outlives that
        # window would hand a stale, already-expired URL to the download if the probe's listing
        # were reused instead of re-fetched — so every probed instance must be listed again right
        # before its download.
        api = self._ready_api()

        _collect_analytics(api, _FakeManager(), should_use_incremental_field=True)

        for instance_id in ("I1", "I2", "IS1"):
            assert [url for url, _ in api.calls].count(_segments_url(instance_id)) == 2

    def test_running_the_backfill_twice_emits_identical_keys(self) -> None:
        first = _collect_analytics(self._ready_api(), _FakeManager())
        api = self._ready_api()
        second = _collect_analytics(api, _FakeManager())

        first_keys = [(row["app_id"], row["processing_date"], row["_line"]) for row in first]
        second_keys = [(row["app_id"], row["processing_date"], row["_line"]) for row in second]
        assert ("A1", date(2026, 8, 2), -1) in first_keys
        # Identical, collision-free keys: the merge folds a re-run to zero new rows per report date.
        assert first_keys == second_keys
        assert len(set(second_keys)) == len(second_keys)
        assert api.posts == []

    def _two_app_backfill_api(self, snapshot_instances: list[tuple[str, str]]) -> _FakeAnalyticsApi:
        bodies: dict[str, dict[str, Any]] = {APPS_URL: _page([_resource("apps", "A1"), _resource("apps", "A2")])}
        segment_payloads: dict[str, bytes] = {}
        snapshot_csv = {
            "A1": "Date,Sessions\n2026-06-09,1\n2026-06-10,2\n2026-07-15,3\n",
            "A2": "Date,Sessions\n2026-04-30,4\n2026-05-01,5\n2026-06-09,6\n",
        }
        for app_id in ("A1", "A2"):
            bodies[f"{BASE_URL}/v1/apps/{app_id}/analyticsReportRequests"] = _page(
                [
                    _resource("analyticsReportRequests", f"REQ-{app_id}", accessType="ONGOING"),
                    _resource("analyticsReportRequests", f"REQS-{app_id}", accessType="ONE_TIME_SNAPSHOT"),
                ]
            )
            for request_id, report_id in ((f"REQ-{app_id}", f"REP-{app_id}"), (f"REQS-{app_id}", f"REPS-{app_id}")):
                bodies[f"{BASE_URL}/v1/analyticsReportRequests/{request_id}/reports"] = _page(
                    [_resource("analyticsReports", report_id, name="App Sessions Standard", category="APP_USAGE")]
                )
            bodies[f"{BASE_URL}/v1/analyticsReports/REP-{app_id}/instances"] = _page(
                [_instance(f"I-{app_id}", "2026-08-01")]
            )
            bodies[f"{BASE_URL}/v1/analyticsReports/REPS-{app_id}/instances"] = _page(
                [_instance(f"{name}-{app_id}", processing_date) for name, processing_date in snapshot_instances]
            )
            payloads = {f"I-{app_id}": _gzip_csv("Date,Sessions\n2026-07-30,9\n")}
            for name, _ in snapshot_instances:
                payloads[f"{name}-{app_id}"] = _gzip_csv(snapshot_csv[app_id])
            for instance_id, payload in payloads.items():
                url = f"https://r.s3.amazonaws.com/{instance_id}"
                bodies[_segments_url(instance_id)] = _page([_segment(f"S-{instance_id}", url, payload)])
                segment_payloads[url] = payload
        return _FakeAnalyticsApi(bodies, segment_payloads=segment_payloads)

    def _snapshot_keys(self, rows: list[dict[str, Any]]) -> list[tuple[str, date, int, date]]:
        return [(row["app_id"], row["processing_date"], row["_line"], row["date"]) for row in rows if row["_line"] < 0]

    def test_history_backfill_pins_one_snapshot_per_app_before_loading_it(self) -> None:
        two_vintages = [("IS-OLD", "2026-07-20"), ("IS-NEW", "2026-08-02")]
        plan = AppStoreConnectHistoryCursor(plan_id="plan-1", boundaries={"A1": "2026-06-10", "A2": "2026-05-01"})
        pin_run = _history_manager(plan)

        pin_rows = _collect_analytics(
            self._two_app_backfill_api(two_vintages),
            _FakeManager(),
            should_use_incremental_field=True,
            history_cursor=pin_run,
        )

        assert pin_rows == []
        pinned = pin_run.staged
        assert pinned is not None and pinned.pinned and not pinned.completed
        assert pinned.snapshot_instances == {"A1": "IS-NEW-A1", "A2": "IS-NEW-A2"}
        assert pinned.boundaries == {"A1": "2026-06-10", "A2": "2026-05-01"}

        for listed, expected_pins in (
            (two_vintages, pinned.snapshot_instances),
            ([*two_vintages, ("IS-LATER", "2026-08-05")], {"A1": "IS-LATER-A1", "A2": "IS-LATER-A2"}),
        ):
            pin_retry_before_commit = _history_manager(plan)
            assert (
                _collect_analytics(
                    self._two_app_backfill_api(listed),
                    _FakeManager(),
                    should_use_incremental_field=True,
                    history_cursor=pin_retry_before_commit,
                )
                == []
            )
            assert pin_retry_before_commit.staged is not None
            assert pin_retry_before_commit.staged.snapshot_instances == expected_pins

        with_replacement = [*two_vintages, ("IS-REPLACEMENT", "2026-08-09")]
        loads = []
        for listed, watermark, resume in (
            (two_vintages, None, None),
            (with_replacement, None, None),
            (with_replacement, "2026-08-05", None),
            (
                with_replacement,
                "2026-08-05",
                AppStoreConnectResumeConfig(processing_date="2026-08-02", include_snapshot=True),
            ),
        ):
            api = self._two_app_backfill_api(listed)
            history = _history_manager(pinned)
            loads.append(
                self._snapshot_keys(
                    _collect_analytics(
                        api,
                        _FakeManager(state=resume),
                        should_use_incremental_field=True,
                        db_incremental_field_last_value=watermark,
                        history_cursor=history,
                    )
                )
            )
            assert history.staged == dataclasses.replace(pinned, completed=True)
            assert api.posts == []
        assert loads[0] == [
            ("A1", date(2026, 8, 2), -1, date(2026, 6, 9)),
            ("A2", date(2026, 8, 2), -1, date(2026, 4, 30)),
        ]
        assert loads[1:] == [loads[0]] * 3

        replaced = self._two_app_backfill_api([("IS-REPLACEMENT", "2026-08-09")])
        expired = _history_manager(pinned)
        with pytest.raises(AppStoreConnectHistoryBackfillError):
            _collect_analytics(replaced, _FakeManager(), should_use_incremental_field=True, history_cursor=expired)
        assert [url for url, _ in replaced.calls if url.startswith("https://r.s3.amazonaws.com/")] == []
        assert expired.staged is None
        assert replaced.posts == []

    @parameterized.expand(
        [
            ("pinned_app_no_longer_read", "A1", False, None),
            (
                "ongoing_gap_after_the_snapshot",
                None,
                True,
                [("A1", date(2026, 8, 2), -1, date(2026, 6, 9)), ("A2", date(2026, 8, 2), -1, date(2026, 4, 30))],
            ),
        ]
    )
    def test_pinned_history_completes_only_once_every_owed_pin_loaded(
        self,
        _case: str,
        app_ids: str | None,
        ongoing_gap: bool,
        expected_keys: list[tuple[str, date, int, date]] | None,
    ) -> None:
        pinned = AppStoreConnectHistoryCursor(
            plan_id="plan-1",
            boundaries={"A1": "2026-06-10", "A2": "2026-05-01"},
            snapshot_instances={"A1": "IS-NEW-A1", "A2": "IS-NEW-A2"},
            pinned=True,
        )
        api = self._two_app_backfill_api([("IS-NEW", "2026-08-02")])
        if ongoing_gap:
            api.bodies[f"{BASE_URL}/v1/analyticsReports/REP-A1/instances"] = _page(
                [_instance("I-A1", "2026-08-01"), _instance("I-LATE-A1", "2026-08-10")]
            )
            api.bodies[_segments_url("I-LATE-A1")] = _page([])
        history = _history_manager(pinned)

        if expected_keys is None:
            with pytest.raises(AppStoreConnectHistoryBackfillError):
                _collect_analytics(
                    api, _FakeManager(), should_use_incremental_field=True, app_ids=app_ids, history_cursor=history
                )
            assert [url for url, _ in api.calls if url.startswith("https://r.s3.amazonaws.com/")] == []
            assert history.staged is None
            return

        rows = _collect_analytics(
            api, _FakeManager(), should_use_incremental_field=True, app_ids=app_ids, history_cursor=history
        )

        assert self._snapshot_keys(rows) == expected_keys
        assert history.staged == dataclasses.replace(pinned, completed=True)

    @parameterized.expand(
        [
            ("planned_app_no_longer_read", "A1", False),
            ("planned_app_snapshot_forbidden", None, True),
        ]
    )
    def test_pin_run_waits_while_a_planned_app_has_no_snapshot_to_pin(
        self, _case: str, app_ids: str | None, snapshot_forbidden: bool
    ) -> None:
        plan = AppStoreConnectHistoryCursor(plan_id="plan-1", boundaries={"A1": "2026-06-10", "A2": "2026-05-01"})
        api = self._two_app_backfill_api([("IS-NEW", "2026-08-02")])
        if snapshot_forbidden:
            api.bodies[f"{BASE_URL}/v1/apps/A2/analyticsReportRequests"] = _page(
                [_resource("analyticsReportRequests", "REQ-A2", accessType="ONGOING")]
            )
            api.forbidden_access_types = ("ONE_TIME_SNAPSHOT",)
        pin_run = _history_manager(plan)

        rows = _collect_analytics(
            api, _FakeManager(), should_use_incremental_field=True, app_ids=app_ids, history_cursor=pin_run
        )

        assert rows == []
        assert pin_run.staged is None

    def test_backfill_pin_cutoff_leaves_no_gap_below_the_watermark(self) -> None:
        plan = AppStoreConnectHistoryCursor(plan_id="plan-1", boundaries={"A1": "2026-08-05"})
        pin_run = _history_manager(plan)

        _collect_analytics(
            self._two_app_backfill_api([("IS-NEW", "2026-08-02")]),
            _FakeManager(),
            should_use_incremental_field=True,
            db_incremental_field_last_value="2026-08-10",
            history_cursor=pin_run,
        )

        assert pin_run.staged is not None
        assert pin_run.staged.boundaries == {"A1": "2026-08-05", "A2": "2026-08-10"}

    @parameterized.expand(
        [
            ("pin_of_the_stored_plan", "plan-1", 0, "plan-1", 1, "plan-1", 1, {"A1": "IS-NEW"}),
            ("completion_keeps_the_stored_pins", "plan-1", 1, "plan-1", 2, "plan-1", 2, {"A1": "IS-OLD"}),
            ("stale_completion_of_an_older_plan", "plan-2", 0, "plan-1", 2, "plan-2", 0, {}),
            ("phase_never_moves_back", "plan-1", 2, "plan-1", 1, "plan-1", 2, {"A1": "IS-OLD"}),
        ]
    )
    def test_staged_history_cursor_never_consumes_another_plan_or_moves_its_pins(
        self,
        _case: str,
        stored_plan: str,
        stored_phase: int,
        candidate_plan: str,
        candidate_phase: int,
        expected_plan: str,
        expected_phase: int,
        expected_pins: dict[str, str],
    ) -> None:
        def cursor(plan_id: str, phase: int, pins: dict[str, str]) -> AppStoreConnectHistoryCursor:
            return AppStoreConnectHistoryCursor(
                plan_id=plan_id, snapshot_instances=pins, pinned=phase >= 1, completed=phase == 2
            )

        history = _history_manager(cursor(stored_plan, stored_phase, {"A1": "IS-OLD"} if stored_phase else {}))

        history.stage(cursor(candidate_plan, candidate_phase, {"A1": "IS-NEW"}))

        assert history.staged is not None
        assert (history.staged.plan_id, history.staged.phase) == (expected_plan, expected_phase)
        assert history.staged.snapshot_instances == expected_pins

    def test_snapshot_ingests_fully_when_no_ongoing_instances_exist_yet(self) -> None:
        # A new source whose snapshot generates before the first ongoing instance has no ongoing
        # coverage to defer to, so every snapshot date lands.
        snapshot = _gzip_csv("Date,Sessions\n2024-06-01,3\n2026-07-15,4\n")
        api = _analytics_api(
            instances=[],
            snapshot_reports=_SNAPSHOT_READY_REPORTS,
            snapshot_instances=[_instance("IS1", "2026-08-02")],
            segments_by_instance={"IS1": [_segment("SS1", "https://r.s3.amazonaws.com/s1", snapshot)]},
            segment_payloads={"https://r.s3.amazonaws.com/s1": snapshot},
        )

        rows = _collect_analytics(api, _FakeManager(), should_use_incremental_field=True)

        assert [(row["processing_date"], row["_line"], row["date"]) for row in rows] == [
            (date(2026, 8, 2), -1, date(2024, 6, 1)),
            (date(2026, 8, 2), -2, date(2026, 7, 15)),
        ]

    def test_duplicate_snapshot_instances_for_one_processing_date_ingest_once(self) -> None:
        # Apple can list several snapshot instances on one processing date; each numbers its rows
        # from -1, so walking more than one would hand different rows the same merge key.
        snapshot = _gzip_csv("Date,Sessions\n2024-06-01,3\n")
        other = _gzip_csv("Date,Sessions\n2024-06-01,999\n")
        api = _analytics_api(
            instances=[],
            snapshot_reports=_SNAPSHOT_READY_REPORTS,
            snapshot_instances=[_instance("IS2", "2026-08-02"), _instance("IS1", "2026-08-02")],
            segments_by_instance={
                "IS1": [_segment("SS1", "https://r.s3.amazonaws.com/s1", snapshot)],
                "IS2": [_segment("SS2", "https://r.s3.amazonaws.com/s2", other)],
            },
            segment_payloads={
                "https://r.s3.amazonaws.com/s1": snapshot,
                "https://r.s3.amazonaws.com/s2": other,
            },
        )

        rows = _collect_analytics(api, _FakeManager())

        assert [(row["processing_date"], row["_line"], row["sessions"]) for row in rows] == [(date(2026, 8, 2), -1, 3)]
        assert _segments_url("IS2") not in [url for url, _ in api.calls]

    @parameterized.expand(
        [
            ("fresh_table", None, None),
            (
                "pending_backfill_after_a_partial_load_moved_the_watermark",
                "2026-07-01",
                AppStoreConnectHistoryCursor(plan_id="plan-1", boundaries={"A1": "2026-06-10"}),
            ),
        ]
    )
    def test_fresh_incremental_sync_holds_until_the_snapshot_is_ready(
        self, _case: str, watermark: str | None, plan: AppStoreConnectHistoryCursor | None
    ) -> None:
        payload = _gzip_csv("Date,Sessions\n2026-07-31,7\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            # Snapshot request exists, generation not finished: no reports under it yet.
            snapshot_reports=[],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/o1": payload},
        )
        manager = _FakeManager()
        history = _history_manager(plan)

        rows = _collect_analytics(
            api,
            manager,
            should_use_incremental_field=True,
            db_incremental_field_last_value=watermark,
            history_cursor=history,
        )

        # Emitting the ongoing rows now would ratchet the watermark past the snapshot's report
        # dates and lock the history out for good, so a fresh incremental table waits.
        assert rows == []
        assert manager.saved == []
        assert _segments_url("I1") not in [url for url, _ in api.calls]
        assert history.staged is None

    def test_full_refresh_does_not_hold_for_a_generating_snapshot(self) -> None:
        # A full refresh rebuilds the table wholesale each run, so the next rebuild picks the
        # history up once it exists — stalling the table would buy nothing.
        payload = _gzip_csv("Date,Sessions\n2026-07-31,7\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            snapshot_reports=[],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/o1": payload},
        )

        rows = _collect_analytics(api, _FakeManager())

        assert [(row["processing_date"], row["_line"]) for row in rows] == [(date(2026, 8, 1), 1)]

    def test_fresh_incremental_sync_holds_while_an_ongoing_instance_below_the_snapshot_is_unready(self) -> None:
        # An ongoing instance without files below the snapshot would stop the walk mid-emission,
        # ratchet the watermark, and strand the history — readiness has to be checked up front.
        ongoing_1 = _gzip_csv("Date,Sessions\n2026-07-30,5\n")
        snapshot = _gzip_csv("Date,Sessions\n2024-06-01,3\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01"), _instance("I2", "2026-08-02")],
            snapshot_reports=_SNAPSHOT_READY_REPORTS,
            snapshot_instances=[_instance("IS1", "2026-08-02")],
            segments_by_instance={
                "I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", ongoing_1)],
                "I2": [],
                "IS1": [_segment("SS1", "https://r.s3.amazonaws.com/s1", snapshot)],
            },
            segment_payloads={
                "https://r.s3.amazonaws.com/o1": ongoing_1,
                "https://r.s3.amazonaws.com/s1": snapshot,
            },
        )
        manager = _FakeManager()

        rows = _collect_analytics(api, manager, should_use_incremental_field=True)

        assert rows == []
        assert manager.saved == []

    def test_per_run_instance_cap_yields_to_a_fresh_snapshot_backfill(self) -> None:
        # Truncating a fresh incremental run below the snapshot would ratchet the watermark and
        # strand the history, so the cap defers to the backfill instead of aborting it.
        api = self._ready_api()

        with patch(f"{MODULE}.ANALYTICS_MAX_INSTANCES_PER_RUN", 1):
            rows = _collect_analytics(api, _FakeManager(), should_use_incremental_field=True)

        assert [(row["processing_date"], row["_line"]) for row in rows] == [
            (date(2026, 8, 1), 1),
            (date(2026, 8, 2), 1),
            (date(2026, 8, 2), -1),
            (date(2026, 8, 2), -2),
        ]

    def test_expired_snapshot_is_rerequested_on_a_fresh_table(self) -> None:
        # A fulfilled request whose instances aged out (Apple keeps them only weeks) can't serve a
        # resync; history is only recoverable by asking Apple to generate a fresh snapshot.
        payload = _gzip_csv("Date,Sessions\n2026-07-31,7\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            snapshot_reports=_SNAPSHOT_READY_REPORTS,
            snapshot_instances=[],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/o1": payload},
        )

        rows = _collect_analytics(api, _FakeManager(), should_use_incremental_field=True)

        assert rows == []
        assert [payload["data"]["attributes"]["accessType"] for _, payload in api.posts] == ["ONE_TIME_SNAPSHOT"]

    @parameterized.expand(
        [
            ("never_requested", {"snapshot_requests_page": []}),
            ("expired", {"snapshot_reports": _SNAPSHOT_READY_REPORTS, "snapshot_instances": []}),
        ]
    )
    def test_a_forbidden_snapshot_request_leaves_the_ongoing_stream_syncing(
        self, _name: str, topology: dict[str, Any]
    ) -> None:
        # Apple gates the snapshot create on Admin, but a Finance or Sales key reads the ongoing
        # reports fine. The backfill only adds to that stream, so its 403 must not take the stream
        # down: the app loses its history, and nothing waits for a snapshot that can never exist.
        payload = _gzip_csv("Date,Sessions\n2026-07-31,7\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/o1": payload},
            forbidden_access_types=("ONE_TIME_SNAPSHOT",),
            **topology,
        )

        rows = _collect_analytics(api, _FakeManager(), should_use_incremental_field=True)

        assert [(row["processing_date"], row["_line"], row["sessions"]) for row in rows] == [(date(2026, 8, 1), 1, 7)]
        assert [payload["data"]["attributes"]["accessType"] for _, payload in api.posts] == ["ONE_TIME_SNAPSHOT"]

    def test_no_new_snapshot_request_while_a_replacement_is_generating(self) -> None:
        # An expired snapshot request next to one that is still generating must not trigger
        # another create, or every sync during the generation window piles a request onto the
        # customer's account.
        payload = _gzip_csv("Date,Sessions\n2026-07-31,7\n")
        api = _analytics_api(
            instances=[_instance("I1", "2026-08-01")],
            snapshot_requests_page=[
                _resource("analyticsReportRequests", "REQS1", accessType="ONE_TIME_SNAPSHOT"),
                _resource("analyticsReportRequests", "REQS2", accessType="ONE_TIME_SNAPSHOT"),
            ],
            snapshot_reports=_SNAPSHOT_READY_REPORTS,
            snapshot_instances=[],
            segments_by_instance={"I1": [_segment("S1", "https://r.s3.amazonaws.com/o1", payload)]},
            segment_payloads={"https://r.s3.amazonaws.com/o1": payload},
        )
        api.bodies[f"{BASE_URL}/v1/analyticsReportRequests/REQS2/reports"] = _page([])

        rows = _collect_analytics(api, _FakeManager(), should_use_incremental_field=True)

        assert rows == []
        assert api.posts == []

    def test_steady_state_incremental_sync_leaves_the_snapshot_alone(self) -> None:
        # A table with a watermark holds ongoing history the source can't see, so no safe
        # report-date boundary exists to dedupe a snapshot against — the backfill only runs on a
        # fresh table (first sync, resync, or full refresh).
        api = self._ready_api()

        rows = _collect_analytics(
            api,
            _FakeManager(),
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 8, 1),
        )

        assert [(row["processing_date"], row["_line"]) for row in rows] == [
            (date(2026, 8, 1), 1),
            (date(2026, 8, 2), 1),
        ]
        assert SNAPSHOT_REPORTS_URL not in [url for url, _ in api.calls]
        assert api.posts == []

    def test_snapshot_inclusion_survives_a_mid_job_retry(self) -> None:
        # Pipelines can persist the watermark per batch, so a retried attempt of a first sync can
        # arrive with a watermark before the snapshot has landed; the resume state carries the
        # inclusion decision across attempts so the retry can't silently drop the history.
        api = self._ready_api()
        manager = _FakeManager(AppStoreConnectResumeConfig(processing_date="2026-08-02", include_snapshot=True))

        rows = _collect_analytics(
            api,
            manager,
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 8, 2),
        )

        assert [(row["processing_date"], row["_line"]) for row in rows] == [
            (date(2026, 8, 2), 1),
            (date(2026, 8, 2), -1),
            (date(2026, 8, 2), -2),
        ]

    def test_snapshot_inclusion_is_saved_before_the_first_batch(self) -> None:
        api = self._ready_api()
        manager = _FakeManager()
        session = MagicMock()
        session.get.side_effect = api.get
        session.post.side_effect = api.post

        with (
            patch(f"{MODULE}._make_session", return_value=session),
            patch(f"{MODULE}._make_segment_download_session", return_value=session),
        ):
            rows = cast(
                Generator[list[dict[str, Any]]],
                get_rows(
                    issuer_id="issuer",
                    key_id="KEY123",
                    private_key=PRIVATE_KEY_PEM,
                    vendor_number=None,
                    endpoint="analytics_app_sessions",
                    logger=MagicMock(),
                    resumable_source_manager=manager,
                    should_use_incremental_field=True,
                ),
            )
            next(rows)
            rows.close()

        decision = manager.namespaces[_ANALYTICS_SNAPSHOT_DECISION_NAMESPACE]
        assert decision.saved == [AppStoreConnectResumeConfig(include_snapshot=True)]
        assert manager.saved == []

        retried_rows = _collect_analytics(
            self._ready_api(),
            manager,
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 8, 1),
        )

        assert [(row["processing_date"], row["_line"]) for row in retried_rows] == [
            (date(2026, 8, 1), 1),
            (date(2026, 8, 2), 1),
            (date(2026, 8, 2), -1),
            (date(2026, 8, 2), -2),
        ]
        assert decision.cleared == 1
        assert not decision.can_resume()


class TestFindAnalyticsReport:
    def _resolve(self, endpoint: str, *apple_names: str) -> str | None:
        config = APP_STORE_CONNECT_ENDPOINTS[endpoint]
        page = _Page(
            resources=[
                _resource("analyticsReports", f"REP{index + 1}", name=name, category=config.analytics_report_category)
                for index, name in enumerate(apple_names)
            ],
            included=[],
            next_url=None,
        )
        with patch(f"{MODULE}._iter_pages", return_value=iter([page])):
            return _find_analytics_report(MagicMock(), MagicMock(), MagicMock(), config, "REQ1")

    @parameterized.expand(
        [
            ("analytics_app_store_downloads", "App Downloads Standard"),
            ("analytics_installations_deletions", "App Store Installation and Deletion Standard"),
            ("analytics_app_store_preorders", "App Store Pre-Orders Standard"),
        ]
    )
    def test_configured_names_resolve_the_report_apple_actually_returns(self, endpoint: str, apple_name: str) -> None:
        # These three streams asked for names Apple never returns, so the lookup resolved nothing and
        # the stream synced an empty table without failing. Fixtures elsewhere use "App Sessions
        # Standard", spelled the same here and at Apple, so they never exercised the mismatch.
        assert self._resolve(endpoint, apple_name) == "REP1"

    def test_match_tolerates_case_and_hyphen_drift(self) -> None:
        # Apple's casing of "Pre-Orders" has drifted before; normalization must resolve it without a
        # config change so a cosmetic rename can't silently blank the stream again.
        assert self._resolve("analytics_app_store_preorders", "App Store Pre-orders Standard") == "REP1"

    @parameterized.expand(
        [
            ("analytics_app_sessions", "analytics_app_sessions_detailed", "App Sessions"),
            ("analytics_app_store_downloads", "analytics_app_store_downloads_detailed", "App Downloads"),
            (
                "analytics_installations_deletions",
                "analytics_installations_deletions_detailed",
                "App Store Installation and Deletion",
            ),
            (
                "analytics_discovery_engagement",
                "analytics_discovery_engagement_detailed",
                "App Store Discovery and Engagement",
            ),
        ]
    )
    def test_standard_and_detailed_variants_resolve_their_own_reports(
        self, standard_endpoint: str, detailed_endpoint: str, base_name: str
    ) -> None:
        # Apple lists both variants of a report under the same request and category, so each config
        # picks from the same page. Resolving the sibling would silently fill one table with the
        # other variant's rows — for the detailed table, rows missing the attribution columns.
        variants = (f"{base_name} Standard", f"{base_name} Detailed")

        assert self._resolve(standard_endpoint, *variants) == "REP1"
        assert self._resolve(detailed_endpoint, *variants) == "REP2"


def _failures() -> _ParseFailureCounter:
    return _ParseFailureCounter(MagicMock(), "sales_reports")


class TestTypedReportValues:
    @parameterized.expand(
        [
            ("month_first_date", "begin_date", "03/04/2026", date(2026, 3, 4)),
            ("single_digit_month_and_day", "begin_date", "3/4/2026", date(2026, 3, 4)),
            ("iso_analytics_date", "date", "2026-03-04", date(2026, 3, 4)),
            # 02/03/2026 must read as February 3, never March 2: the parse is month-first by
            # Apple's report spec, independent of any locale or dayfirst heuristic.
            ("ambiguous_date_reads_month_first", "event_date", "02/03/2026", date(2026, 2, 3)),
            ("padded_date", "end_date", " 03/04/2026 ", date(2026, 3, 4)),
            ("count", "units", "3", 3),
            ("negative_refund_count", "units", "-2", -2),
            ("count_with_thousands_separator", "units", "1,234", 1234),
            ("whole_valued_float_count", "units", "3.0", 3),
            ("price", "customer_price", "0.99", 0.99),
            ("price_with_thousands_separator", "customer_price", "1,234.56", 1234.56),
            ("unmapped_column_untouched", "promo_code", "0099", "0099"),
            ("identifier_stays_text", "apple_identifier", "123456789", "123456789"),
        ]
    )
    def test_mapped_columns_parse_and_unmapped_stay_text(
        self, _name: str, column: str, value: str, expected: Any
    ) -> None:
        failures = _failures()

        parsed = _typed_report_value(column, value, failures)

        assert parsed == expected
        assert type(parsed) is type(expected)
        assert failures.counts == {}

    @parameterized.expand([("empty", "begin_date", ""), ("whitespace", "units", "  ")])
    def test_blank_cells_are_null_but_not_counted_as_failures(self, _name: str, column: str, value: str) -> None:
        failures = _failures()

        assert _typed_report_value(column, value, failures) is None
        assert failures.counts == {}

    @parameterized.expand(
        [
            # A heuristic parser would read 13/01/2026 as January 13 once the month overflows;
            # rejecting it keeps a mis-formatted file loud instead of silently day-first.
            ("day_first_date", "begin_date", "13/01/2026"),
            ("nonsense_date", "begin_date", "garbage"),
            ("out_of_range_date", "begin_date", "04/31/2026"),
            ("non_numeric_count", "units", "N/A"),
            ("fractional_count", "units", "2.5"),
            ("currency_prefixed_price", "customer_price", "USD 0.99"),
            ("non_finite_price", "customer_price", "inf"),
        ]
    )
    def test_unparseable_values_are_null_and_counted(self, _name: str, column: str, value: str) -> None:
        failures = _failures()

        assert _typed_report_value(column, value, failures) is None
        assert failures.counts == {column: 1}


class TestReportColumnNames:
    @parameterized.expand(
        [
            ("spaces", "Developer Proceeds", "developer_proceeds"),
            ("acronym", "CMB", "cmb"),
            ("punctuation", "Provider Country", "provider_country"),
            ("parenthesis", "Units (Net)", "units_net"),
            ("dash", "Apple-Identifier", "apple_identifier"),
            ("padding", "  Begin Date  ", "begin_date"),
            ("unnamed", "  ", "column"),
        ]
    )
    def test_header_is_normalized_to_snake_case(self, _name: str, header: str, expected: str) -> None:
        assert _normalize_report_column(header) == expected


class TestParseReport:
    def test_gzipped_tsv_becomes_keyed_and_typed_rows(self) -> None:
        tsv = (
            "Provider\tSKU\tUnits\tCustomer Price\tDeveloper Proceeds\tBegin Date\tEnd Date\tApple Identifier\n"
            "APPLE\tacme-pro\t3\t2.99\t2.10\t03/04/2026\t03/04/2026\t123456789\n"
            "APPLE\tacme-lite\t1\t0.99\t0.70\t03/04/2026\t03/04/2026\t123456789\n"
        )

        rows = _parse_report(gzip.compress(tsv.encode()), date(2026, 3, 4), _failures())

        # Dates and quantities arrive typed; identifier-like numeric columns stay text because
        # they are join keys, not quantities.
        assert rows == [
            {
                "provider": "APPLE",
                "sku": "acme-pro",
                "units": 3,
                "customer_price": 2.99,
                "developer_proceeds": 2.10,
                "begin_date": date(2026, 3, 4),
                "end_date": date(2026, 3, 4),
                "apple_identifier": "123456789",
                "report_date": date(2026, 3, 4),
                "_line": 1,
            },
            {
                "provider": "APPLE",
                "sku": "acme-lite",
                "units": 1,
                "customer_price": 0.99,
                "developer_proceeds": 0.70,
                "begin_date": date(2026, 3, 4),
                "end_date": date(2026, 3, 4),
                "apple_identifier": "123456789",
                "report_date": date(2026, 3, 4),
                "_line": 2,
            },
        ]

    def test_blank_lines_are_skipped_so_line_numbers_stay_dense(self) -> None:
        tsv = "SKU\tUnits\nacme-pro\t3\n\n \nacme-lite\t1\n"

        rows = _parse_report(gzip.compress(tsv.encode()), date(2026, 3, 4), _failures())

        assert [(row["sku"], row["_line"]) for row in rows] == [("acme-pro", 1), ("acme-lite", 2)]

    def test_short_rows_are_padded_with_none(self) -> None:
        tsv = "SKU\tUnits\tDevice\nacme-pro\t3\n"

        rows = _parse_report(gzip.compress(tsv.encode()), date(2026, 3, 4), _failures())

        assert rows[0]["device"] is None

    def test_uncompressed_payload_is_parsed_too(self) -> None:
        # urllib3 unwraps a `Content-Encoding: gzip` body before we see it.
        rows = _parse_report(b"SKU\tUnits\nacme-pro\t3\n", date(2026, 3, 4), _failures())

        assert rows[0]["sku"] == "acme-pro"

    @parameterized.expand([("empty", b""), ("header_only", b"SKU\tUnits\n")])
    def test_reports_without_data_rows_yield_nothing(self, _name: str, payload: bytes) -> None:
        assert _parse_report(payload, date(2026, 3, 4), _failures()) == []


class TestSalesReports:
    def _api(self, tsv_by_date: dict[str, str]) -> _FakeReportApi:
        return _FakeReportApi(tsv_by_date)

    def test_missing_vendor_number_fails_loudly(self) -> None:
        with pytest.raises(ValueError, match="vendor number"):
            _collect("sales_reports", _FakeApi({}), _FakeManager(), vendor_number=None)

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_walks_dates_forward_from_the_watermark_and_skips_empty_days(self) -> None:
        api = self._api({"2026-03-02": "SKU\tUnits\nacme\t1\n", "2026-03-04": "SKU\tUnits\nacme\t2\n"})

        rows = _collect(
            "sales_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        # Yesterday (2026-03-04) is the newest date Apple has published; 03-03 404s and is skipped.
        assert [(row["report_date"], row["units"]) for row in rows] == [
            (date(2026, 3, 2), 1),
            (date(2026, 3, 4), 2),
        ]
        assert [params["filter[reportDate]"] for _, params in api.calls] == ["2026-03-02", "2026-03-03", "2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_subscription_report_tolerates_apples_misleading_400(self) -> None:
        # Apple 400s (instead of 404) a subscription-family report request for a date with no report
        # available yet — a documented Apple API quirk, not a real credentials failure. It must not
        # poison-pill the walk by raising on every retry of the same day.
        api = _FakeReportApi({"2026-03-04": "SKU\tUnits\nacme\t1\n"}, missing_status_code=400)

        rows = _collect(
            "subscription_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert [(row["report_date"], row["units"]) for row in rows] == [(date(2026, 3, 4), 1)]
        assert api.report_dates("SUBSCRIPTION") == ["2026-03-02", "2026-03-03", "2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_sales_report_tolerates_an_expired_report_as_gone(self) -> None:
        # Apple 410s a report date that has fallen out of its retention window instead of 404ing it —
        # the oldest day in the lookback hits this on a cold start. It must not poison-pill the walk by
        # raising on every retry of that day.
        api = _FakeReportApi({"2026-03-04": "SKU\tUnits\nacme\t1\n"}, sales_status_code=410)

        rows = _collect(
            "sales_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert [(row["report_date"], row["units"]) for row in rows] == [(date(2026, 3, 4), 1)]
        assert api.report_dates("SALES") == ["2026-03-02", "2026-03-03", "2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_unknown_vendor_number_fails_instead_of_completing_empty(self) -> None:
        # Apple words a vendor number it doesn't know exactly like an empty subscription day, so a
        # typo used to be tolerated across the whole lookback and complete with zero rows. The sales
        # report separates the two, and an unknown vendor number now fails the sync.
        api = _FakeReportApi({}, missing_status_code=400, sales_status_code=400)

        with pytest.raises(AppStoreConnectReportError, match="does not recognize the vendor number"):
            _collect(
                "subscription_reports",
                api,
                _FakeManager(),
                vendor_number="85234567",
                should_use_incremental_field=True,
                db_incremental_field_last_value=date(2026, 3, 2),
            )

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_vendor_number_is_checked_once_per_run(self) -> None:
        # The check costs an extra request. Repeating it per tolerated day would add one for every
        # day of the lookback window.
        api = _FakeReportApi({}, missing_status_code=400)

        _collect(
            "subscription_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert api.report_dates("SUBSCRIPTION") == ["2026-03-02", "2026-03-03", "2026-03-04"]
        assert api.report_dates("SALES") == ["2026-03-02"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_unreadable_sales_report_leaves_the_day_tolerated(self) -> None:
        # A key with a Finance role but no Sales role can read the subscription report and not the
        # sales one. The check can't run, so it must not fail a sync it cannot judge.
        api = _FakeReportApi({}, missing_status_code=400, sales_error=Exception("403 Client Error: Forbidden"))

        rows = _collect(
            "subscription_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert rows == []
        assert api.report_dates("SUBSCRIPTION") == ["2026-03-02", "2026-03-03", "2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_sales_report_vendor_number_400_fails_fast(self) -> None:
        api = _FakeReportApi({}, sales_status_code=400)

        with pytest.raises(AppStoreConnectReportError, match="does not recognize the vendor number"):
            _collect(
                "sales_reports",
                api,
                _FakeManager(),
                vendor_number="85234567",
                should_use_incremental_field=True,
                db_incremental_field_last_value=date(2026, 3, 2),
            )

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_subscription_report_unrecognized_400_fails_loudly(self) -> None:
        # A 400 whose body is not Apple's "no data" quirk is a genuinely malformed request (a wrong
        # version or sub type). It must fail rather than read as an empty day across the whole
        # lookback, so an operator can tell a bad request from a quiet account.
        api = _FakeReportApi(
            {},
            missing_status_code=400,
            missing_error_detail="filter[version] '9_9' is not a valid value",
        )

        with pytest.raises(AppStoreConnectReportError, match="rejected a report request as invalid"):
            _collect(
                "subscription_reports",
                api,
                _FakeManager(),
                vendor_number="85234567",
                should_use_incremental_field=True,
                db_incremental_field_last_value=date(2026, 3, 4),
            )

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_all_empty_run_logs_a_warning(self) -> None:
        # Every day tolerated as empty and no rows anywhere: log once at the end so an operator can
        # tell an account with no subscription data from a request Apple keeps rejecting.
        api = _FakeReportApi({}, missing_status_code=400)
        logger = MagicMock()

        rows = _collect(
            "subscription_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            logger=logger,
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert rows == []
        warnings = [call.args[0] for call in logger.warning.call_args_list]
        run_summary = [message for message in warnings if "produced no rows" in message]
        assert len(run_summary) == 1
        assert "days_tolerated_as_empty=3" in run_summary[0]
        assert "Invalid vendor number specified" in run_summary[0]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_run_with_rows_does_not_log_the_empty_warning(self) -> None:
        api = _FakeReportApi({"2026-03-04": "SKU\tUnits\nacme\t1\n"}, missing_status_code=400)
        logger = MagicMock()

        _collect(
            "subscription_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            logger=logger,
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert not any("produced no rows" in call.args[0] for call in logger.warning.call_args_list)

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_unparseable_values_are_nulled_with_counted_warnings(self) -> None:
        # Three bad units and one bad date must produce one first-occurrence warning per column
        # plus one end-of-run summary, never one log line per value.
        tsv = "SKU\tUnits\tBegin Date\nsku-1\tN/A\t03/04/2026\nsku-2\tN/A\t04/31/2026\nsku-3\tN/A\t03/04/2026\n"
        api = self._api({"2026-03-04": tsv})
        logger = MagicMock()

        rows = _collect(
            "sales_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            logger=logger,
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 4),
        )

        assert [row["units"] for row in rows] == [None, None, None]
        assert [row["begin_date"] for row in rows] == [date(2026, 3, 4), None, date(2026, 3, 4)]
        warning_messages = [call.args[0] for call in logger.warning.call_args_list]
        assert len(warning_messages) == 3
        assert "'units': 3" in warning_messages[-1]
        assert "'begin_date': 1" in warning_messages[-1]

    @parameterized.expand(
        [
            ("sales_500_on_newest_day", "sales_reports", "2026-03-04", 500, False),
            ("subscription_503_on_newest_day", "subscription_reports", "2026-03-04", 503, False),
            ("server_error_on_an_older_day", "sales_reports", "2026-03-03", 500, True),
            ("rate_limit_on_newest_day", "sales_reports", "2026-03-04", 429, True),
        ]
    )
    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_server_error_only_on_the_newest_day_ends_the_walk_without_failing(
        self, _name: str, endpoint: str, failing_date: str, status_code: int, should_raise: bool
    ) -> None:
        api = _FakeReportApi(
            {"2026-03-02": "SKU\tUnits\nacme\t1\n", "2026-03-03": "SKU\tUnits\nacme\t2\n"},
            error_status_by_date={failing_date: status_code},
        )
        manager = _FakeManager()

        def collect() -> list[dict[str, Any]]:
            return _collect(
                endpoint,
                api,
                manager,
                vendor_number="85234567",
                should_use_incremental_field=True,
                db_incremental_field_last_value=date(2026, 3, 2),
            )

        if should_raise:
            with pytest.raises(requests.HTTPError):
                collect()
            return

        rows = collect()

        assert [(row["report_date"], row["units"]) for row in rows] == [(date(2026, 3, 2), 1), (date(2026, 3, 3), 2)]
        assert manager.saved[-1].report_date == "2026-03-04"

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_sends_the_report_type_filters_from_settings(self) -> None:
        api = self._api({"2026-03-04": "SKU\tUnits\nacme\t1\n"})

        _collect(
            "subscription_event_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 4),
        )

        _, params = api.calls[0]
        assert params["filter[reportType]"] == "SUBSCRIPTION_EVENT"
        assert params["filter[reportSubType]"] == "SUMMARY"
        assert params["filter[frequency]"] == "DAILY"
        assert params["filter[version]"] == "1_4"
        assert params["filter[vendorNumber]"] == "85234567"

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_first_sync_starts_one_retention_window_back(self) -> None:
        api = self._api({})

        _collect("sales_reports", api, _FakeManager(), vendor_number="85234567")

        first_requested = api.calls[0][1]["filter[reportDate]"]
        assert first_requested == (date(2026, 3, 5) - timedelta(days=SALES_REPORT_LOOKBACK_DAYS)).isoformat()

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_future_watermark_is_clamped_to_the_newest_published_date(self) -> None:
        api = self._api({})

        _collect(
            "sales_reports",
            api,
            _FakeManager(),
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2027, 1, 1),
        )

        assert [params["filter[reportDate]"] for _, params in api.calls] == ["2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_bookmark_advances_to_the_next_unfetched_date(self) -> None:
        api = self._api({"2026-03-02": "SKU\tUnits\nacme\t1\n"})
        manager = _FakeManager()

        _collect(
            "sales_reports",
            api,
            manager,
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 2),
        )

        assert [state.report_date for state in manager.saved] == ["2026-03-03", "2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_resumes_from_the_saved_report_date(self) -> None:
        api = self._api({})
        manager = _FakeManager(AppStoreConnectResumeConfig(report_date="2026-03-04"))

        _collect(
            "sales_reports",
            api,
            manager,
            vendor_number="85234567",
            should_use_incremental_field=True,
            db_incremental_field_last_value=date(2026, 3, 1),
        )

        assert [params["filter[reportDate]"] for _, params in api.calls] == ["2026-03-04"]

    @time_machine.travel("2026-03-05 09:00:00", tick=False)
    def test_per_run_day_cap_stops_the_walk(self) -> None:
        api = self._api({})

        with patch(f"{MODULE}.SALES_REPORT_MAX_DAYS_PER_RUN", 2):
            _collect(
                "sales_reports",
                api,
                _FakeManager(),
                vendor_number="85234567",
                should_use_incremental_field=True,
                db_incremental_field_last_value=date(2026, 3, 1),
            )

        assert [params["filter[reportDate]"] for _, params in api.calls] == ["2026-03-01", "2026-03-02"]


class TestCheckCredentials:
    @parameterized.expand([("ok", 200), ("unauthorized", 401), ("forbidden", 403), ("server_error", 500)])
    def test_returns_the_probe_status(self, _name: str, status_code: int) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code, json={}))) as network:
            status, message = check_credentials("issuer", "KEY123", PRIVATE_KEY_PEM)

        assert status == status_code
        assert message is None
        assert {request.path for request in network.requests_log} == {"/v1/apps"}
        assert {request.param("limit") for request in network.requests_log} == {"1"}

    def test_unusable_key_reports_before_any_request(self) -> None:
        with scripted_network([]) as network:
            status, message = check_credentials("issuer", "KEY123", "not-a-key")

        assert status is None
        assert message is not None
        assert network.requests_log == []
        assert network.session_options == []

    def test_network_failure_reports_no_status(self) -> None:
        with scripted_network(always(ConnectionError("boom"))) as network:
            status, message = check_credentials("issuer", "KEY123", PRIVATE_KEY_PEM)

        assert status is None
        assert message is None
        assert {request.path for request in network.requests_log} == {"/v1/apps"}


class TestSourceResponse:
    @parameterized.expand([(name,) for name in ENDPOINTS])
    def test_response_matches_the_endpoint_catalog(self, endpoint: str) -> None:
        config = APP_STORE_CONNECT_ENDPOINTS[endpoint]

        response = _driver(vendor_number="85234567").run(endpoint, []).response

        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == config.primary_keys
        assert response.sort_mode == "asc"
        if config.partition_key:
            assert response.partition_keys == [config.partition_key]
            assert response.partition_mode == "datetime"
        else:
            assert response.partition_keys is None
            assert response.partition_mode is None


def _forbidden_response(**fields: str) -> MagicMock:
    return _json_response({"errors": [fields]}, status_code=403)


class TestForbiddenErrors:
    @parameterized.expand(
        [
            (
                "role",
                "FORBIDDEN_ERROR",
                "The role of this API key cannot read this resource",
                APP_STORE_CONNECT_READ_FORBIDDEN_ERROR,
            ),
            (
                "agreement",
                "FORBIDDEN.REQUIRED_AGREEMENTS_MISSING_OR_EXPIRED",
                "A required agreement is missing or has expired.",
                APP_STORE_CONNECT_AGREEMENT_REQUIRED_ERROR,
            ),
        ]
    )
    def test_read_403_carries_apples_words_and_the_matching_message(
        self, _name: str, code: str, detail: str, expected: str
    ) -> None:
        session = MagicMock()
        session.get.return_value = _forbidden_response(code=code, detail=detail)

        with pytest.raises(AppStoreConnectPermissionError) as exc:
            _get(session, f"{BASE_URL}/v1/salesReports", token_provider=_FakeTokenProvider(), logger=MagicMock())

        message = str(exc.value)
        assert message.startswith(expected)
        assert code in message
        assert detail in message

    @parameterized.expand(
        [
            ("fresh_create", [], "FORBIDDEN_ERROR", APP_STORE_CONNECT_ANALYTICS_CREATE_FORBIDDEN_ERROR),
            (
                "stopped_for_inactivity",
                [_resource("analyticsReportRequests", "REQ1", accessType="ONGOING", stoppedDueToInactivity=True)],
                "FORBIDDEN_ERROR",
                APP_STORE_CONNECT_ANALYTICS_INACTIVE_ERROR,
            ),
            (
                "agreement_on_fresh_create",
                [],
                "FORBIDDEN.REQUIRED_AGREEMENTS_MISSING_OR_EXPIRED",
                APP_STORE_CONNECT_AGREEMENT_REQUIRED_ERROR,
            ),
            (
                "agreement_wins_over_inactivity",
                [_resource("analyticsReportRequests", "REQ1", accessType="ONGOING", stoppedDueToInactivity=True)],
                "FORBIDDEN.REQUIRED_AGREEMENTS_MISSING_OR_EXPIRED",
                APP_STORE_CONNECT_AGREEMENT_REQUIRED_ERROR,
            ),
        ]
    )
    def test_create_403_reports_the_create_role_not_a_read_role(
        self, _name: str, requests_page: list[dict[str, Any]], code: str, expected: str
    ) -> None:
        session = MagicMock()
        session.get.return_value = _json_response(_page(requests_page))
        session.post.return_value = _forbidden_response(code=code, detail="Admin role required")
        report_requests = [_flatten_resource(resource) for resource in requests_page]

        with pytest.raises(AppStoreConnectPermissionError) as exc:
            _ensure_report_request(session, _FakeTokenProvider(), MagicMock(), "A1", report_requests)

        message = str(exc.value)
        assert message.startswith(expected)
        # Apple's own words reach the raised message, and the create case never blames Finance or
        # Sales — the read roles the key demonstrably uses on the sales_reports table.
        assert "Admin role required" in message
        assert "Finance" not in message and "Sales" not in message
