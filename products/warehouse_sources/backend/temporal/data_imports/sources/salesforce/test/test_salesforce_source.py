import pytest
from unittest.mock import Mock

from requests import HTTPError

from posthog.integrations.contracts import IntegrationRecord

from products.warehouse_sources.backend.temporal.data_imports.sources.common.testing import (
    ScriptedResponse,
    route,
    scripted_network,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.salesforce import (
    SalesforceSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.salesforce import auth
from products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.source import SalesforceSource


class TestSalesforceSourceNonRetryableErrors:
    def setup_method(self):
        self.source = SalesforceSource()

    @pytest.mark.parametrize(
        "error_message",
        [
            "Integration not found: 157911",
            "ValueError: Integration not found: 42",
        ],
    )
    def test_deleted_integration_is_non_retryable(self, error_message):
        # OAuthMixin.get_oauth_integration raises "Integration not found: <id>" when the linked
        # Salesforce integration was deleted. The id is volatile, so we match the stable prefix.
        non_retryable_errors = self.source.get_non_retryable_errors()

        assert any(pattern in error_message for pattern in non_retryable_errors), (
            f"Expected '{error_message}' to match a non-retryable pattern"
        )

    def test_not_found_is_non_retryable_with_a_curated_message(self):
        # An org still on the previous Salesforce release answers 404 to every path of the pinned
        # version, so the raw error stores the instance url and the SOQL query verbatim.
        error_message = (
            "404 Client Error: Not Found for url: https://example.my.salesforce.com"
            "/services/data/v67.0/query?q=SELECT+FIELDS%28ALL%29+FROM+Contact"
        )
        non_retryable_errors = self.source.get_non_retryable_errors()

        matched = [pattern for pattern in non_retryable_errors if pattern in error_message]
        assert matched == ["404 Client Error: Not Found for url"]

        friendly = non_retryable_errors[matched[0]]
        assert friendly is not None
        assert "salesforce.com" not in friendly
        assert "404" not in friendly


class TestSalesforceSourceVersions:
    def setup_method(self):
        self.source = SalesforceSource()

    def test_new_sources_default_to_v67(self):
        assert self.source.default_version == "v67.0"
        assert self.source.resolve_api_version(None) == "v67.0"

    @pytest.mark.parametrize("version", ["v61.0", "v67.0"])
    def test_existing_pin_is_honored(self, version):
        # Pinned rows keep their version even after the default bump.
        assert version in self.source.supported_versions
        assert self.source.resolve_api_version(version) == version


_CONFIG = SalesforceSourceConfig(salesforce_integration_id=42)
_TEAM_ID = 7
_INSTANCE_URL = "https://example.my.salesforce.com"
_CUSTOM_OBJECT = "sample__WarehouseItem__c"
_SOBJECTS_PATH = "/services/data/v61.0/sobjects"


@pytest.fixture
def salesforce_connection(monkeypatch: pytest.MonkeyPatch) -> SalesforceSource:
    source = SalesforceSource()
    integration = Mock(
        spec=IntegrationRecord,
        kind="salesforce",
        refresh_token="test-refresh-token",
        access_token="test-access-token",
        config={"instance_url": _INSTANCE_URL},
    )
    monkeypatch.setattr(source, "get_oauth_integration", Mock(return_value=integration))
    monkeypatch.setattr(auth, "salesforce_refresh_access_token", Mock(return_value="test-refreshed-token"))
    return source


def test_discovers_queryable_standard_and_custom_objects(salesforce_connection: SalesforceSource) -> None:
    listing = ScriptedResponse(
        json={
            "sobjects": [
                {"name": "Account", "label": "Account", "queryable": True, "custom": False},
                {"name": "Asset", "label": "Asset", "queryable": True, "custom": False},
                {"name": _CUSTOM_OBJECT, "label": "Warehouse Item", "queryable": True, "custom": True},
                {"name": "WarehouseSettings__c", "label": "Settings", "queryable": False, "custom": True},
            ]
        }
    )
    with scripted_network(route({_SOBJECTS_PATH: [listing]})) as network:
        schemas = salesforce_connection.get_schemas(_CONFIG, _TEAM_ID, api_version="v61.0")

    [request] = network.requests_log
    assert request.method == "GET"
    assert request.path == _SOBJECTS_PATH
    assert request.headers.get("authorization") in {"Bearer test-access-token", "Bearer test-refreshed-token"}
    assert [schema.name for schema in schemas].count("Account") == 1
    additions = {schema.name: schema for schema in schemas if schema.name in {"Asset", _CUSTOM_OBJECT}}
    assert additions.keys() == {"Asset", _CUSTOM_OBJECT}
    assert additions[_CUSTOM_OBJECT].label == "Warehouse Item"
    assert all(not schema.should_sync_default and not schema.supports_incremental for schema in additions.values())
    assert "WarehouseSettings__c" not in {schema.name for schema in schemas}


@pytest.mark.parametrize("filterable", [True, False])
def test_targeted_describe_reports_only_usable_cursors(
    salesforce_connection: SalesforceSource, filterable: bool
) -> None:
    describe_path = f"{_SOBJECTS_PATH}/{_CUSTOM_OBJECT}/describe"
    description = ScriptedResponse(
        json={
            "name": _CUSTOM_OBJECT,
            "label": "Warehouse Item",
            "queryable": True,
            "fields": [
                {"name": "Id", "type": "id", "filterable": True, "sortable": True},
                {"name": "LastModifiedDate", "type": "datetime", "filterable": filterable, "sortable": True},
            ],
        }
    )
    with scripted_network(route({describe_path: [description]})) as network:
        legacy_schema, schema = salesforce_connection.get_schemas(
            _CONFIG, _TEAM_ID, names=["Account", _CUSTOM_OBJECT], api_version="v61.0"
        )

    assert [request.path for request in network.requests_log] == [describe_path]
    assert legacy_schema.name == "Account"
    assert schema.name == _CUSTOM_OBJECT
    assert schema.supports_incremental is filterable
    assert [field["field"] for field in schema.incremental_fields] == (["LastModifiedDate"] if filterable else [])


def test_targeted_describe_skips_an_object_that_no_longer_exists(salesforce_connection: SalesforceSource) -> None:
    missing = "Retired__c"
    description = ScriptedResponse(
        json={
            "name": _CUSTOM_OBJECT,
            "queryable": True,
            "fields": [{"name": "Id", "type": "id", "filterable": True, "sortable": True}],
        }
    )
    with scripted_network(
        route(
            {
                f"{_SOBJECTS_PATH}/{missing}/describe": [ScriptedResponse(status=404, json=[])],
                f"{_SOBJECTS_PATH}/{_CUSTOM_OBJECT}/describe": [description],
            }
        )
    ):
        schemas = salesforce_connection.get_schemas(
            _CONFIG, _TEAM_ID, names=[missing, _CUSTOM_OBJECT], api_version="v61.0"
        )

    assert [schema.name for schema in schemas] == [_CUSTOM_OBJECT]


@pytest.mark.parametrize(
    ("response", "error"),
    [(ScriptedResponse(json={}), ValueError), (ScriptedResponse(status=403, json=[]), HTTPError)],
)
def test_incomplete_catalog_fails_discovery(
    salesforce_connection: SalesforceSource, response: ScriptedResponse, error: type[Exception]
) -> None:
    with (
        scripted_network(route({_SOBJECTS_PATH: [response]})),
        pytest.raises(error),
    ):
        salesforce_connection.get_schemas(_CONFIG, _TEAM_ID, api_version="v61.0")


@pytest.mark.parametrize("names", [["Account"], []])
def test_schema_lookup_does_not_require_discovery_for_legacy_or_empty_selection(names: list[str]) -> None:
    with scripted_network([]) as network:
        schemas = SalesforceSource().get_schemas(_CONFIG, _TEAM_ID, names=names)

    assert [schema.name for schema in schemas] == names
    assert all(schema.supports_incremental for schema in schemas)
    assert not network.requests_log


@pytest.mark.parametrize(
    ("kind", "instance_url", "error"),
    [
        ("pardot", _INSTANCE_URL, "Select a Salesforce connection"),
        ("salesforce", "https://example.com", "invalid instance address"),
        ("salesforce", "https://attacker.example\\.salesforce.com", "invalid instance address"),
    ],
)
def test_discovery_rejects_an_invalid_connection_before_sending_credentials(
    monkeypatch: pytest.MonkeyPatch, kind: str, instance_url: str, error: str
) -> None:
    source = SalesforceSource()
    integration = Mock(spec=IntegrationRecord, kind=kind, config={"instance_url": instance_url})
    monkeypatch.setattr(source, "get_oauth_integration", Mock(return_value=integration))

    with scripted_network([]) as network, pytest.raises(ValueError, match=error):
        source.get_schemas(_CONFIG, _TEAM_ID)
    assert not network.requests_log
