import datetime
import dataclasses
from typing import Any

import pytest

from products.warehouse_sources.sources.filemaker import filemaker
from products.warehouse_sources.sources.filemaker._config import FileMakerAuthMethodConfig, FileMakerSourceConfig
from products.warehouse_sources.sources.filemaker.filemaker import (
    FileMakerAuth,
    FileMakerResumeConfig,
    normalize_host,
    validate_credentials,
)
from products.warehouse_sources.sources.filemaker.source import FileMakerSource
from products.warehouse_sources.sources.sdk import ExternalDataSchemaSyncType, IntegrationAccountListingError
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    scripted_network,
    source_inputs,
)

HOST = "https://fms.example.com"
OTTO_ROOT = "/otto/fmi/odata/v4/Sales"
BASIC_ROOT = "/fmi/odata/v4/Sales"

# Shaped like FileMaker Server's JSON `$metadata`: entity sets sit in the schema next to the entity
# types, the record's modification timestamp carries `@VersionID`, and properties without `$Type`
# are strings.
METADATA: dict[str, Any] = {
    "$Version": "4.01",
    "@ServerVersion": "FileMaker OData 22.0",
    "Sales": {
        "orders": {"$Kind": "EntitySet", "$Type": "Sales.orders_"},
        "order lines": {"$Kind": "EntitySet", "$Type": "Sales.order lines_"},
        "orders_": {
            "$Kind": "EntityType",
            "@TableID": "FMTID:1065092",
            "@FMComment": "One row per order",
            "$Key": ["id", "serial"],
            "id": {"$Type": "Edm.String"},
            "serial": {"$Type": "Edm.Decimal"},
            "placed on": {"$Type": "Edm.Date", "$Nullable": True},
            "CreationTimestamp": {"$Type": "Edm.DateTimeOffset"},
            "ModificationTimestamp": {"$Type": "Edm.DateTimeOffset", "@VersionID": True},
            "receipt": {"$Type": "Edm.Stream", "$Nullable": True},
            "customer": {"$Kind": "NavigationProperty", "$Type": "Sales.customers_"},
        },
        "order lines_": {
            "$Kind": "EntityType",
            "sku": {"$Nullable": True},
            "qty": {"$Type": "Edm.Decimal", "$Nullable": True},
        },
    },
}


def _config(*, otto: bool = True) -> FileMakerSourceConfig:
    auth = (
        FileMakerAuthMethodConfig(selection="otto_api_key", api_key="dk_secret", database="Sales")
        if otto
        else FileMakerAuthMethodConfig(selection="basic", username="sync", password="hunter2", database="Sales")
    )
    return FileMakerSourceConfig(host=HOST, auth_method=auth)


def _driver(*, otto: bool = True) -> SourceDriver:
    return SourceDriver(FileMakerSource(), _config(otto=otto))


def _page(*rows: dict[str, Any]) -> ScriptedResponse:
    return ScriptedResponse(json={"value": list(rows)})


def _order(rowid: int, modified: str = "2026-06-18T15:56:11Z") -> dict[str, Any]:
    return {
        "ROWID": rowid,
        "ROWMODID": 1,
        "id": f"order-{rowid}",
        "serial": rowid,
        "placed on": "2026-06-01",
        "CreationTimestamp": "2026-06-01T09:00:00Z",
        "ModificationTimestamp": modified,
    }


class _NoResume:
    def can_resume(self) -> bool:
        return False

    def save_state(self, state: FileMakerResumeConfig) -> None:
        pass


def _first_page_request(**changes: Any) -> Any:
    inputs = dataclasses.replace(
        source_inputs(
            "orders",
            incremental_field="ModificationTimestamp",
            db_incremental_field_last_value="2026-06-01T00:00:00Z",
        ),
        **changes,
    )
    with scripted_network([ScriptedResponse(json=METADATA), _page(_order(1))]) as network:
        response = filemaker.filemaker_source(
            host=HOST,
            auth=FileMakerAuth(uses_otto=True, api_key="dk_secret"),
            database="Sales",
            inputs=inputs,
            resumable_source_manager=_NoResume(),  # type: ignore[arg-type]
        )
        list(response.items())
    return network.requests_log[1]


@pytest.fixture(autouse=True)
def small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filemaker, "PAGE_SIZE", 2)


class TestPagination:
    def test_full_refresh_walks_rowid_keyset_to_the_short_page(self) -> None:
        result = _driver().run(
            "orders",
            [ScriptedResponse(json=METADATA), _page(_order(1), _order(2)), _page(_order(7))],
        )

        assert result.raised is None
        assert result.paths == [f"{OTTO_ROOT}/$metadata", f"{OTTO_ROOT}/orders", f"{OTTO_ROOT}/orders"]
        # `$` stays literal and spaces are %20: FileMaker ignores `%24top` and rejects `+`.
        assert result.urls[1].endswith(
            "?$select=%22id%22,%22serial%22,%22placed%20on%22,%22CreationTimestamp%22,"
            "%22ModificationTimestamp%22,%22ROWID%22,%22ROWMODID%22&$orderby=ROWID&$top=2"
        )
        assert result.requests[2].param("$filter") == "ROWID gt 2"
        assert result.requests[1].headers["authorization"] == "Bearer dk_secret"
        assert result.requests[1].headers["prefer"] == "fmodata.include-specialcolumns"
        assert [row["ROWID"] for row in result.rows] == [1, 2, 7]
        assert result.saved_states == [FileMakerResumeConfig(last_rowid=2), FileMakerResumeConfig(last_rowid=7)]
        assert result.response is not None
        assert result.response.primary_keys == ["id", "serial"]

    def test_full_refresh_resumes_after_the_saved_rowid(self) -> None:
        result = _driver().run(
            "orders",
            [ScriptedResponse(json=METADATA), _page(_order(9))],
            resume_state=FileMakerResumeConfig(last_rowid=8),
        )

        assert result.raised is None
        assert result.requests[1].param("$filter") == "ROWID gt 8"

    def test_a_page_that_does_not_advance_fails_the_sync(self) -> None:
        result = _driver().run(
            "orders",
            [ScriptedResponse(json=METADATA), _page(_order(1), _order(2)), _page(_order(1), _order(2))],
            resume_state=FileMakerResumeConfig(last_rowid=0),
        )

        assert isinstance(result.raised, filemaker.FileMakerODataError)
        assert "not advancing" in str(result.raised)


class TestIncremental:
    @pytest.mark.parametrize(
        ("field", "last_value", "expected_filter", "expected_orderby"),
        [
            (
                "ModificationTimestamp",
                datetime.datetime(2026, 6, 1, 12, 30, 15, 900000, tzinfo=datetime.UTC),
                '"ModificationTimestamp" ne null and "ModificationTimestamp" ge 2026-06-01T12:30:15Z',
                '"ModificationTimestamp",ROWID',
            ),
            ("ROWID", 41, "ROWID gt 41", "ROWID"),
        ],
    )
    def test_first_page_filters_on_the_server(
        self, field: str, last_value: Any, expected_filter: str, expected_orderby: str
    ) -> None:
        result = _driver().run(
            "orders",
            [ScriptedResponse(json=METADATA), _page(_order(42))],
            should_use_incremental_field=True,
            incremental_field=field,
            db_incremental_field_last_value=last_value,
        )

        assert result.raised is None
        assert result.requests[1].param("$filter") == expected_filter
        assert result.requests[1].param("$orderby") == expected_orderby
        assert result.response is not None
        assert result.response.sort_mode == "asc"

    @pytest.mark.parametrize(
        ("sync_type", "operator"),
        [
            (ExternalDataSchemaSyncType.INCREMENTAL, "ge"),
            # Append never merges on the key, so re-reading the boundary rows would duplicate them.
            (ExternalDataSchemaSyncType.APPEND, "gt"),
        ],
    )
    def test_the_lower_bound_includes_the_boundary_only_when_rows_merge(
        self, sync_type: ExternalDataSchemaSyncType, operator: str
    ) -> None:
        request = _first_page_request(sync_type=sync_type)

        assert request.param("$filter") == (
            f'"ModificationTimestamp" ne null and "ModificationTimestamp" {operator} 2026-06-01T00:00:00Z'
        )

    def test_timestamp_pages_continue_after_the_last_timestamp_and_rowid(self) -> None:
        result = _driver().run(
            "orders",
            [
                ScriptedResponse(json=METADATA),
                _page(_order(5, "2026-06-18T15:56:11Z"), _order(3, "2026-06-18T15:56:12Z")),
                _page(_order(4, "2026-06-18T15:56:12Z")),
            ],
            should_use_incremental_field=True,
            incremental_field="ModificationTimestamp",
            db_incremental_field_last_value="2026-06-01T00:00:00Z",
        )

        assert result.raised is None
        assert result.requests[2].param("$filter") == (
            '"ModificationTimestamp" ne null and ("ModificationTimestamp" gt 2026-06-18T15:56:12Z or '
            '("ModificationTimestamp" eq 2026-06-18T15:56:12Z and ROWID gt 3))'
        )
        assert result.saved_states[0] == FileMakerResumeConfig(
            last_rowid=3, last_incremental_value="2026-06-18T15:56:12Z"
        )

    def test_picked_columns_keep_the_keyset_cursor_and_primary_key_fields(self) -> None:
        request = _first_page_request(enabled_columns=["placed on", "id"])

        assert request.param("$select") == ('"id","placed on","ROWID","ROWMODID","ModificationTimestamp","serial"')


class TestRowShaping:
    def test_types_are_read_from_metadata(self) -> None:
        result = _driver(otto=False).run("orders", [ScriptedResponse(json=METADATA), _page(_order(1))])

        assert result.raised is None
        assert result.paths[0] == f"{BASIC_ROOT}/$metadata"
        assert result.requests[0].headers["authorization"].startswith("Basic ")
        row = result.rows[0]
        assert row["ModificationTimestamp"] == datetime.datetime(2026, 6, 18, 15, 56, 11, tzinfo=datetime.UTC)
        assert row["placed on"] == datetime.date(2026, 6, 1)

    def test_table_without_a_key_or_containers_falls_back_to_rowid(self) -> None:
        result = _driver().run(
            "order lines", [ScriptedResponse(json=METADATA), _page({"ROWID": 1, "ROWMODID": 0, "sku": "A-1"})]
        )

        assert result.raised is None
        assert result.paths[1] == f"{OTTO_ROOT}/order%20lines"
        # Nothing to leave out, so no `$select`: a table with hundreds of fields keeps a short URL.
        assert result.requests[1].param("$select") is None
        assert result.response is not None
        assert result.response.primary_keys == ["ROWID"]


class TestDiscovery:
    def test_schemas_come_from_metadata(self) -> None:
        with scripted_network([ScriptedResponse(json=METADATA)]) as network:
            schemas = {schema.name: schema for schema in FileMakerSource().get_schemas(_config(), team_id=1)}

        # `odata.metadata=none` would strip the `@VersionID` and `@FMComment` annotations read below.
        assert network.requests_log[0].headers["accept"] == "application/json"
        orders = schemas["orders"]
        assert [column[0] for column in orders.columns] == [
            "id",
            "serial",
            "placed on",
            "CreationTimestamp",
            "ModificationTimestamp",
            "ROWID",
            "ROWMODID",
        ]
        assert orders.detected_primary_keys == ["id", "serial"]
        assert orders.description == "One row per order"
        fields = orders.incremental_fields
        assert (fields[0]["field"], fields[0].get("recommended")) == ("ModificationTimestamp", True)
        assert {f["field"] for f in fields[1:]} == {"CreationTimestamp", "ROWID"}
        assert not any(f.get("recommended") for f in fields[1:])
        assert schemas["order lines"].columns[0] == ("sku", "text", True)
        assert schemas["order lines"].detected_primary_keys == ["ROWID"]

    def test_metadata_that_expands_past_the_column_limit_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Many entity sets can point at one wide type, so a small `$metadata` expands per set.
        namespace = dict(METADATA["Sales"])
        for index in range(3):
            namespace[f"orders copy {index}"] = {"$Kind": "EntitySet", "$Type": "Sales.orders_"}
        monkeypatch.setattr(filemaker, "MAX_DISCOVERED_COLUMNS", 20)

        with pytest.raises(filemaker.FileMakerODataError, match="more than 20 columns"):
            filemaker.parse_metadata({**METADATA, "Sales": namespace})


class TestTransport:
    def test_a_redirect_body_is_bounded_by_the_byte_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(filemaker, "MAX_RESPONSE_BYTES", 16)
        redirect = ScriptedResponse(status=302, headers={"Location": f"{HOST}/elsewhere"}, body=b"x" * 64)

        with scripted_network([redirect]) as network:
            with pytest.raises(ValueError, match="exceeded the 16-byte limit"):
                filemaker.list_databases(HOST, FileMakerAuth(uses_otto=True, api_key="dk_secret"))

        assert len(network.requests_log) == 1


class TestValidateCredentials:
    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            (ScriptedResponse(json={"value": []}), None),
            (
                ScriptedResponse(status=401, json={"error": "Api Key is not for the given database. #ref3"}),
                "The OttoFMS API key does not have access to the database 'Sales'.",
            ),
            (
                ScriptedResponse(status=401, json={"error": "Api Key is invalid. #ref1"}),
                "FileMaker rejected the credentials",
            ),
            (
                ScriptedResponse(status=501, json={"error": {"code": "802", "message": "(802): Unable to open file"}}),
                "FileMaker Server could not open the database 'Sales'",
            ),
            (
                ScriptedResponse(body=b"<html>login</html>", headers={"Content-Type": "text/html"}),
                "FileMaker returned a response that is not JSON",
            ),
        ],
    )
    def test_maps_filemaker_answers_to_messages(self, response: ScriptedResponse, expected: str | None) -> None:
        with scripted_network([response]):
            ok, message = validate_credentials(HOST, FileMakerAuth(uses_otto=True, api_key="dk_secret"), "Sales")

        assert ok is (expected is None)
        if expected is None:
            assert message is None
        else:
            assert message is not None and message.startswith(expected)

    def test_missing_credentials_never_reach_the_server(self) -> None:
        with scripted_network([]):
            ok, message = validate_credentials(HOST, FileMakerAuth(uses_otto=False, username="sync"), "Sales")

        assert (ok, message) == (False, "Enter the FileMaker username and password")


class TestNormalizeHost:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("fms.example.com", "https://fms.example.com"),
            ("https://fms.example.com:8443/", "https://fms.example.com:8443"),
        ],
    )
    def test_accepts_an_https_origin(self, value: str, expected: str) -> None:
        assert normalize_host(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "http://fms.example.com",
            "https://fms.example.com/fmi/odata/v4",
            "https://user:pass@fms.example.com",
            "https://fms.example.com\\@evil.example.com",
        ],
    )
    def test_rejects_anything_but_an_https_origin(self, value: str) -> None:
        with pytest.raises(ValueError, match="Invalid FileMaker Server URL"):
            normalize_host(value)


class TestDatabasePicker:
    @pytest.mark.parametrize(
        ("credentials", "expected_path", "expected_authorization"),
        [
            # The picker sends only its own option's credentials, so the API key alone picks OttoFMS.
            ({"host": HOST, "api_key": "dk_secret"}, "/otto/fmi/odata/v4/$metadata", "Bearer dk_secret"),
            ({"host": HOST, "username": "sync", "password": "hunter2"}, "/fmi/odata/v4/$metadata", "Basic "),
        ],
    )
    def test_lists_the_databases_the_credentials_can_open(
        self, credentials: dict[str, str], expected_path: str, expected_authorization: str
    ) -> None:
        source = FileMakerSource()
        body = {"value": [{"name": "Sales", "kind": "EntityContainer"}, {"name": "Archive", "kind": "EntityContainer"}]}
        with scripted_network([ScriptedResponse(json=body)]) as network:
            accounts = source.get_credential_accounts(source.parse_config(credentials), team_id=1)

        assert [account.value for account in accounts] == ["Archive", "Sales"]
        assert network.requests_log[0].path == expected_path
        assert network.requests_log[0].headers["authorization"].startswith(expected_authorization)

    @pytest.mark.parametrize(
        ("credentials", "response"),
        [
            (
                {"host": HOST, "api_key": "dk_bad"},
                ScriptedResponse(status=401, json={"error": "Api Key is invalid. #ref1"}),
            ),
            # FileMaker Server answers a wrong password here with error 9 and status 501, not 401.
            (
                {"host": HOST, "username": "sync", "password": "wrong"},
                ScriptedResponse(status=501, json={"error": {"code": "9", "message": "(9): Access denied"}}),
            ),
        ],
    )
    def test_rejected_credentials_explain_the_fallback(
        self, credentials: dict[str, str], response: ScriptedResponse
    ) -> None:
        source = FileMakerSource()
        with scripted_network([response]):
            with pytest.raises(IntegrationAccountListingError, match="You can still type the database name"):
                source.get_credential_accounts(source.parse_config(credentials), team_id=1)

    def test_a_missing_database_fails_validation_before_any_request(self) -> None:
        config = FileMakerSourceConfig(
            host=HOST, auth_method=FileMakerAuthMethodConfig(selection="otto_api_key", api_key="dk_secret")
        )
        with scripted_network([]):
            assert FileMakerSource().validate_credentials(config, team_id=1) == (
                False,
                "Pick or enter the FileMaker database",
            )
