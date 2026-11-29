from typing import Any

import pytest

from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)
from products.warehouse_sources.sources.vultr._config import VultrSourceConfig
from products.warehouse_sources.sources.vultr.settings import VULTR_PER_PAGE
from products.warehouse_sources.sources.vultr.source import VultrSource
from products.warehouse_sources.sources.vultr.vultr import (
    ACCOUNT_PERMISSION_REASON,
    VULTR_ACCOUNT_ACCESS_ERROR,
    _redact_secrets,
    validate_credentials,
)


class TestGetResource:
    def test_per_page_is_within_vultr_max(self) -> None:
        # Vultr rejects per_page above 500.
        assert 0 < VULTR_PER_PAGE <= 500


class TestValidateCredentials:
    @pytest.mark.parametrize(
        "status_code,schema_name,expected_valid",
        [
            pytest.param(200, None, True, id="200_create"),
            pytest.param(200, "instances", True, id="200_schema"),
            pytest.param(401, None, False, id="401_invalid_token"),
            pytest.param(401, "instances", False, id="401_invalid_token_schema"),
            # A token that 403s on both the account and the data endpoint can never sync, so it is
            # rejected even at create rather than saved as a source that fails every run.
            pytest.param(403, None, False, id="403_create_fully_blocked"),
            pytest.param(403, "instances", False, id="403_rejected_per_schema"),
            pytest.param(500, None, False, id="5xx_unexpected"),
        ],
    )
    def test_status_code_mapping(self, status_code: int, schema_name: str | None, expected_valid: bool) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code, json={}))):
            valid, error = validate_credentials("key", schema_name)

        assert valid is expected_valid
        if expected_valid:
            assert error is None
        else:
            assert error is not None

    @pytest.mark.parametrize(
        "schema_name,expected_valid,expected_error",
        [
            # A sub-user token whose ACL blocks /v2/account but permits /v2/instances is usable, so a
            # create-time 403 on the account endpoint is confirmed against a real data endpoint.
            pytest.param(None, True, None, id="create_accepts_subuser_token"),
            # The same token cannot sync the account table, and the cause is its ACL, not an IP block.
            pytest.param("account", False, VULTR_ACCOUNT_ACCESS_ERROR, id="account_schema_names_account_access"),
        ],
    )
    def test_403_with_readable_data_endpoint(
        self, schema_name: str | None, expected_valid: bool, expected_error: str | None
    ) -> None:
        with scripted_network(
            [ScriptedResponse(status=403, json={}), ScriptedResponse(status=200, json={})]
        ) as network:
            valid, error = validate_credentials("key", schema_name)

        assert valid is expected_valid
        assert error == expected_error
        assert network.requests_log[-1].path == "/v2/instances"
        assert len(network.requests_log) == 2


class TestEndpointPermissions:
    @pytest.mark.parametrize(
        "status,expected_reason",
        [
            pytest.param(403, ACCOUNT_PERMISSION_REASON, id="403_denied"),
            pytest.param(200, None, id="200_reachable"),
            # A server error is not a missing permission.
            pytest.param(500, None, id="5xx_not_a_denial"),
        ],
    )
    def test_account_is_probed(self, status: int, expected_reason: str | None) -> None:
        with scripted_network(always(ScriptedResponse(status=status, json={}))) as network:
            permissions = VultrSource().get_endpoint_permissions(
                VultrSourceConfig(api_key="k"), team_id=1, endpoints=["account", "instances"]
            )

        assert permissions == {"account": expected_reason, "instances": None}
        # The transport retries a 5xx, so only the set of paths is fixed.
        assert {r.path for r in network.requests_log} == {"/v2/account"}

    def test_no_request_without_account(self) -> None:
        with scripted_network(always(ScriptedResponse(status=403, json={}))) as network:
            permissions = VultrSource().get_endpoint_permissions(
                VultrSourceConfig(api_key="k"), team_id=1, endpoints=["instances", "regions"]
            )

        assert permissions == {"instances": None, "regions": None}
        assert network.requests_log == []


class TestRedactSecrets:
    @pytest.mark.parametrize(
        "row,expected",
        [
            pytest.param(
                {"id": "i-1", "default_password": "hunter2", "label": "web"},
                {"id": "i-1", "label": "web"},
                id="instance_default_password",
            ),
            pytest.param(
                {"id": "db-1", "password": "s3cret", "access_key": "ak", "access_cert": "ac", "host": "h"},
                {"id": "db-1", "host": "h"},
                id="managed_database_credentials",
            ),
            pytest.param(
                # Managed databases nest read-replica objects that carry their own credentials.
                {
                    "id": "db-1",
                    "read_replicas": [{"id": "r-1", "password": "p"}],
                    "ferretdb_credentials": {"password": "p2", "user": "u"},
                },
                {"id": "db-1", "read_replicas": [{"id": "r-1"}], "ferretdb_credentials": {"user": "u"}},
                id="nested_credentials",
            ),
            pytest.param(
                {"id": "b-1", "amount": 10, "description": "invoice"},
                {"id": "b-1", "amount": 10, "description": "invoice"},
                id="no_secrets_untouched",
            ),
        ],
    )
    def test_strips_secret_fields_at_any_depth(self, row: dict[str, Any], expected: dict[str, Any]) -> None:
        assert _redact_secrets(row) == expected


class TestVultrSourceWiring:
    def test_source_redacts_rows_and_disables_sample_capture(self) -> None:
        page = {
            "instances": [{"id": "i-1", "default_password": "hunter2", "label": "web"}],
            "meta": {"links": {"next": ""}},
        }

        result = SourceDriver(VultrSource(), VultrSourceConfig(api_key="k")).run(
            "instances", [ScriptedResponse(json=page)]
        )

        # Credentials are stripped before rows reach the warehouse table.
        assert result.rows == [{"id": "i-1", "label": "web"}]
        # Raw responses carry secrets, so the source must opt out of HTTP sample capture.
        assert result.session_options[0]["capture"] is False

    def test_invoice_items_are_numbered_per_invoice_across_pages(self) -> None:
        def item(description: str) -> dict[str, Any]:
            return {"description": description, "product": "Vultr Cloud Compute", "units": 720, "total": 5.0}

        script = route(
            {
                "/v2/billing/invoices/101/items": [
                    ScriptedResponse(json={"invoice_items": [item("a"), item("b")], "meta": {"links": {"next": "c2"}}}),
                    ScriptedResponse(json={"invoice_items": [item("c")], "meta": {"links": {"next": ""}}}),
                ],
                "/v2/billing/invoices/102/items": [
                    ScriptedResponse(json={"invoice_items": [item("d")], "meta": {"links": {"next": ""}}}),
                ],
                "/v2/billing/invoices": [
                    ScriptedResponse(
                        json={
                            "billing_invoices": [{"id": 101, "amount": 15.0}, {"id": 102, "amount": 5.0}],
                            "meta": {"links": {"next": ""}},
                        }
                    ),
                ],
            }
        )

        result = SourceDriver(VultrSource(), VultrSourceConfig(api_key="k")).run("invoice_items", script)

        assert result.raised is None
        assert [(r["invoice_id"], r["line_number"], r["description"]) for r in result.rows] == [
            (101, 1, "a"),
            (101, 2, "b"),
            (101, 3, "c"),
            (102, 1, "d"),
        ]
        assert not any(key.startswith("_invoices_") for row in result.rows for key in row)

    @pytest.mark.parametrize(
        "schema_name,parent_path,parent_key,id_key",
        [
            pytest.param("instance_bandwidth", "/v2/instances", "instances", "instance_id", id="instance"),
            pytest.param("bare_metal_bandwidth", "/v2/bare-metals", "bare_metals", "bare_metal_id", id="bare_metal"),
        ],
    )
    def test_bandwidth_turns_each_date_into_a_row(
        self, schema_name: str, parent_path: str, parent_key: str, id_key: str
    ) -> None:
        usage = {"incoming_bytes": 10, "outgoing_bytes": 20}
        script = route(
            {
                f"{parent_path}/p-1/bandwidth": [
                    ScriptedResponse(json={"bandwidth": {"2020-07-25": usage, "2020-07-26": usage}})
                ],
                # Destroyed after the parent listing: skipped, not a failed sync.
                f"{parent_path}/p-2/bandwidth": [ScriptedResponse(status=404, json={"error": "Invalid id."})],
                f"{parent_path}/p-3/bandwidth": [ScriptedResponse(json={"bandwidth": {}})],
                parent_path: [
                    ScriptedResponse(
                        json={
                            parent_key: [
                                {"id": "p-1", "default_password": "hunter2"},
                                {"id": "p-2"},
                                {"id": "p-3"},
                            ],
                            "meta": {"links": {"next": ""}},
                        }
                    ),
                ],
            }
        )

        result = SourceDriver(VultrSource(), VultrSourceConfig(api_key="k")).run(schema_name, script)

        assert result.raised is None
        assert result.rows == [
            {id_key: "p-1", "date": "2020-07-25", "incoming_bytes": 10, "outgoing_bytes": 20},
            {id_key: "p-1", "date": "2020-07-26", "incoming_bytes": 10, "outgoing_bytes": 20},
        ]
