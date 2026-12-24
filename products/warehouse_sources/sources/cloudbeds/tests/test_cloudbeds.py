from typing import Any

from unittest import mock

from parameterized import parameterized

from products.warehouse_sources.sources.cloudbeds._config import CloudbedsSourceConfig
from products.warehouse_sources.sources.cloudbeds.cloudbeds import (
    CLOUDBEDS_API_VERSION_V1_2,
    CLOUDBEDS_API_VERSION_V1_3,
    PAGE_SIZE,
    PROPERTY_ID_REQUIRED_MESSAGE,
    CloudbedsResumeConfig,
    cloudbeds_source,
    validate_credentials,
)
from products.warehouse_sources.sources.cloudbeds.settings import CLOUDBEDS_ENDPOINTS, ENDPOINTS
from products.warehouse_sources.sources.cloudbeds.source import CloudbedsSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _driver(property_id: str | None = None) -> SourceDriver:
    return SourceDriver(CloudbedsSource(), CloudbedsSourceConfig(api_key="cbat_key", property_id=property_id))


def _response(rows: list[dict[str, Any]] | None = None, *, body: dict[str, Any] | None = None) -> ScriptedResponse:
    items = rows or []
    return ScriptedResponse(
        json=body if body is not None else {"success": True, "data": items, "count": len(items), "total": len(items)}
    )


def _transactions(rows: list[dict[str, Any]], next_page_token: str | None = None) -> ScriptedResponse:
    return ScriptedResponse(json={"transactions": rows, "nextPageToken": next_page_token})


def _hotels(*property_ids: str) -> ScriptedResponse:
    return _response([{"propertyID": property_id} for property_id in property_ids])


class TestPagination:
    def _full_page(self, start: int) -> list[dict[str, Any]]:
        return [{"reservationID": str(start + i)} for i in range(PAGE_SIZE)]

    def test_paginates_by_page_number_and_checkpoints_after_full_page(self) -> None:
        result = _driver().run("reservations", [_response(self._full_page(0)), _response([{"reservationID": "999"}])])

        assert result.raised is None
        assert len(result.rows) == PAGE_SIZE + 1
        assert result.params("pageNumber") == ["1", "2"]
        assert result.params("pageSize") == [str(PAGE_SIZE), str(PAGE_SIZE)]
        # Checkpoint saved after the first full page (points at page 2); the short page then ends it.
        assert result.saved_states == [CloudbedsResumeConfig(page=2)]
        assert result.committed_states == [CloudbedsResumeConfig(page=2)]

    def test_resumes_from_saved_page(self) -> None:
        result = _driver().run(
            "reservations", [_response([{"reservationID": "5"}])], resume_state=CloudbedsResumeConfig(page=3)
        )

        assert result.raised is None
        assert result.rows == [{"reservationID": "5"}]
        # Page 1 and 2 must never be fetched on resume.
        assert result.params("pageNumber") == ["3"]

    def test_transactions_page_by_body_token_and_checkpoint_it(self) -> None:
        result = _driver(property_id="12345").run(
            "transactions", [_transactions([{"id": "1"}], "tok-2"), _transactions([{"id": "2"}])]
        )

        assert result.raised is None
        assert result.rows == [{"id": "1"}, {"id": "2"}]
        bodies = [request.json() for request in result.requests]
        assert "pageToken" not in bodies[0]
        assert bodies[1]["pageToken"] == "tok-2"
        assert result.saved_states == [CloudbedsResumeConfig(page_token="tok-2")]

    def test_transactions_resume_from_saved_token(self) -> None:
        result = _driver(property_id="12345").run(
            "transactions", [_transactions([{"id": "9"}])], resume_state=CloudbedsResumeConfig(page_token="tok-5")
        )

        assert result.raised is None
        assert result.rows == [{"id": "9"}]
        assert [request.json()["pageToken"] for request in result.requests] == ["tok-5"]

    @parameterized.expand(
        [
            ("legacy_page_checkpoint", CloudbedsResumeConfig(page=3), True),
            ("accounting_token_checkpoint", CloudbedsResumeConfig(page_token="tok-5"), False),
        ]
    )
    def test_transactions_drop_a_checkpoint_from_the_retired_wire(
        self, _name: str, saved: CloudbedsResumeConfig, expect_cleared: bool
    ) -> None:
        manager = mock.MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = saved

        cloudbeds_source(
            api_key="cbat_key",
            endpoint="transactions",
            team_id=1,
            job_id="job",
            resumable_source_manager=manager,
            api_version=CLOUDBEDS_API_VERSION_V1_3,
            property_id="12345",
        )

        # The pipeline reads can_resume() after the source is built. A getTransactions page number
        # left in place would make it append Accounting rows to the old table instead of replacing it.
        assert manager.clear_state.called is expect_cleared

    def test_rooms_are_flattened_with_property_id(self) -> None:
        result = _driver().run(
            "rooms",
            [
                _response(
                    [
                        {
                            "propertyID": "1",
                            "propertyName": "Hotel One",
                            "rooms": [{"roomID": "r1", "roomName": "101"}, {"roomID": "r2", "roomName": "102"}],
                        },
                        {"propertyID": "2", "propertyName": "Hotel Two", "rooms": []},
                    ]
                )
            ],
        )

        assert result.raised is None
        # Each nested room becomes its own row with the parent propertyID copied in; the parent with
        # an empty `rooms` list contributes nothing.
        assert result.rows == [
            {"roomID": "r1", "roomName": "101", "propertyID": "1"},
            {"roomID": "r2", "roomName": "102", "propertyID": "1"},
        ]

    def test_users_are_exploded_out_of_the_per_property_map(self) -> None:
        # getUsers keys `data` by property ID instead of returning a list, so each property's users
        # arrive nested under the ID they belong to.
        result = _driver().run(
            "users",
            [
                _response(
                    None,
                    body={
                        "success": True,
                        "data": {
                            "1": [{"userID": "u1", "email": "a@example.com"}, {"userID": "u2"}],
                            "2": [{"userID": "u1", "email": "a@example.com"}],
                        },
                    },
                )
            ],
        )

        assert result.raised is None
        # The same user at two properties must stay two rows, each carrying its own propertyID -
        # that is what makes the ["propertyID", "userID"] key unique.
        assert result.rows == [
            {"userID": "u1", "email": "a@example.com", "propertyID": "1"},
            {"userID": "u2", "propertyID": "1"},
            {"userID": "u1", "email": "a@example.com", "propertyID": "2"},
        ]

    @parameterized.expand([("rate_plans", "propertyIDs"), ("users", "property_ids"), ("sources", "propertyIDs")])
    def test_property_is_scoped_under_the_param_the_endpoint_accepts(self, endpoint: str, param: str) -> None:
        result = _driver(property_id="12345").run(endpoint, [_response(body={"success": True, "data": {}})])

        assert result.raised is None
        # These methods spell the property filter their own way; sending `propertyID` instead
        # would leave a group credential reading every property it can see.
        assert result.requests[0].param(param) == "12345"
        assert result.requests[0].param("propertyID") is None

    def test_taxes_and_fees_are_keyed_by_their_own_id_and_include_old_versions(self) -> None:
        result = _driver().run(
            "taxes_and_fees",
            [
                _response(
                    [
                        {"type": "tax", "taxID": "7", "feeID": None, "name": "City tax"},
                        {"type": "fee", "feeID": "7", "name": "Resort fee"},
                        {"type": "tax", "taxID": "8", "isDeleted": True, "childId": "9"},
                    ]
                )
            ],
        )

        assert result.raised is None
        # A tax and a fee can share an ID, so the key is the type plus whichever ID the row carries.
        assert [(row["type"], row["taxOrFeeID"]) for row in result.rows] == [("tax", "7"), ("fee", "7"), ("tax", "8")]
        # Transactions keep the ID of the tax version they were charged under, so the old versions
        # must be requested or those IDs resolve to nothing.
        assert result.requests[0].param("includeDeleted") == "true"
        assert result.requests[0].param("includeExpired") == "true"

    @parameterized.expand(
        [
            ("no_id_fields", {"type": "tax", "name": "City tax"}),
            ("empty_ids", {"type": "fee", "feeID": "", "taxID": None}),
        ]
    )
    def test_tax_or_fee_without_an_id_fails_loud(self, _name: str, row: dict[str, Any]) -> None:
        result = _driver().run("taxes_and_fees", [_response([row])])

        # A null key would merge every such row into one, so a changed shape must stop the sync.
        assert isinstance(result.raised, ValueError)
        assert "taxOrFeeID" in str(result.raised)


class TestApiVersion:
    @parameterized.expand([(CLOUDBEDS_API_VERSION_V1_2,), (CLOUDBEDS_API_VERSION_V1_3,)])
    def test_requested_version_is_the_url_segment(self, api_version: str) -> None:
        result = _driver().run("reservations", [_response([{"reservationID": "1"}])], api_version=api_version)

        assert result.raised is None
        # The resolved pin must reach the request path verbatim so a v1.2-pinned source never drifts
        # onto v1.3 (the default) or vice versa.
        assert result.paths == [f"/api/{api_version}/getReservations"]

    @parameterized.expand([(CLOUDBEDS_API_VERSION_V1_2,), (CLOUDBEDS_API_VERSION_V1_3,)])
    def test_transactions_read_the_accounting_api_under_every_version(self, api_version: str) -> None:
        result = _driver().run(
            "transactions", [_hotels("12345"), _transactions([{"id": "1"}])], api_version=api_version
        )

        assert result.raised is None
        # getTransactions stops serving under every PMS version, so no pin may fall back to it. The
        # property lookup still uses the pinned PMS version.
        assert result.paths == [f"/api/{api_version}/getHotels", "/accounting/v1.0/transactions"]
        transactions_request = result.requests[1]
        assert transactions_request.method == "POST"
        assert transactions_request.headers["x-property-id"] == "12345"
        assert transactions_request.headers["authorization"] == "Bearer cbat_key"
        body = transactions_request.json()
        assert body["filters"]["and"][0]["field"] == "transaction_datetime"
        assert body["limit"] == 1100

    @parameterized.expand([("no_property", ()), ("several_properties", ("1", "2"))])
    def test_transactions_without_a_resolvable_property_fail_loud(
        self, _name: str, property_ids: tuple[str, ...]
    ) -> None:
        result = _driver().run("transactions", [_hotels(*property_ids)])

        assert isinstance(result.raised, ValueError)
        assert str(result.raised) == PROPERTY_ID_REQUIRED_MESSAGE
        assert PROPERTY_ID_REQUIRED_MESSAGE in CloudbedsSource().get_non_retryable_errors()


class TestFailLoud:
    @parameterized.expand(
        [("missing_data_key", {"success": True}), ("success_false", {"success": False, "message": "Access denied"})]
    )
    def test_missing_data_fails_loud(self, _name: str, body: dict[str, Any]) -> None:
        result = _driver().run("reservations", [_response(body=body)])

        # A 200 body without `data` (a `success: false` envelope or a changed shape) must fail loud,
        # not silently sync 0 rows.
        assert isinstance(result.raised, ValueError)
        assert "matched nothing" in str(result.raised)
        assert result.rows == []

    @parameterized.expand(
        [
            ("unauthorized", 401, "Unauthorized"),
            ("forbidden", 403, "Forbidden"),
        ]
    )
    def test_auth_failure_raises_matchable_error(self, _name: str, status: int, reason: str) -> None:
        result = _driver().run("reservations", [ScriptedResponse(status=status, json={"success": False})])

        assert isinstance(result.raised, Exception)
        message = str(result.raised)
        # The stable "<status> Client Error: <reason> for url: https://api.cloudbeds.com" prefix is
        # what get_non_retryable_errors matches on to surface an actionable message.
        assert message.startswith(f"{status} Client Error: {reason} for url: https://api.cloudbeds.com")
        assert any(key in message for key in CloudbedsSource().get_non_retryable_errors())

    def test_api_key_is_never_leaked_into_error(self) -> None:
        # The tracked session redacts the credential from raised errors.
        result = _driver().run("reservations", [ScriptedResponse(status=401)])

        assert isinstance(result.raised, Exception)
        assert "cbat_key" not in str(result.raised)
        assert result.requests[0].headers["authorization"] == "Bearer cbat_key"
        assert "cbat_key" in result.session_options[0]["redact_values"]


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, True, None),
        ]
    )
    def test_status_mapping(
        self,
        _name: str,
        status: int,
        expected_valid: bool,
        expected_message: str | None,
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=status))) as network:
            assert validate_credentials("cbat_key", CLOUDBEDS_API_VERSION_V1_3) == (expected_valid, expected_message)
        assert network.requests_log[0].path == "/api/v1.3/getHotels"

    def test_probe_scopes_to_property_when_configured(self) -> None:
        with scripted_network([ScriptedResponse()]) as network:
            validate_credentials("cbat_key", CLOUDBEDS_API_VERSION_V1_3, property_id="12345")
        assert network.requests_log[0].param("propertyID") == "12345"

    @parameterized.expand([(CLOUDBEDS_API_VERSION_V1_2,), (CLOUDBEDS_API_VERSION_V1_3,)])
    def test_probe_url_carries_requested_version(self, api_version: str) -> None:
        with scripted_network([ScriptedResponse()]) as network:
            validate_credentials("cbat_key", api_version)
        assert network.requests_log[0].url.startswith(f"https://api.cloudbeds.com/api/{api_version}/getHotels")


class TestCloudbedsSourceResponse:
    @parameterized.expand([(e,) for e in ENDPOINTS])
    def test_source_response_shape(self, endpoint: str) -> None:
        body: dict[str, Any] = {"success": True, "data": {} if endpoint == "users" else []}
        if endpoint == "transactions":
            body = {"transactions": [], "nextPageToken": None}
        result = _driver(property_id="12345").run(endpoint, [_response(body=body)])

        assert result.raised is None
        assert result.response is not None
        assert result.response.name == endpoint
        assert result.response.primary_keys == CLOUDBEDS_ENDPOINTS[endpoint].primary_keys
        # No creation timestamp is verified stable across every object, so we don't partition.
        assert result.response.partition_mode is None

    def test_endpoint_catalog_is_consistent(self) -> None:
        assert set(CLOUDBEDS_ENDPOINTS) == set(ENDPOINTS)
        assert all(config.primary_keys for config in CLOUDBEDS_ENDPOINTS.values())
