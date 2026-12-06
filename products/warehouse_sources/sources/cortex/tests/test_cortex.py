from datetime import UTC, datetime
from typing import Any, cast

from unittest.mock import Mock, patch

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.cortex._config import CortexSourceConfig
from products.warehouse_sources.sources.cortex.cortex import (
    _encode_entity_tag,
    _format_cortex_datetime,
    _normalize_dependency,
    cortex_source,
    get_resource,
    validate_credentials,
)
from products.warehouse_sources.sources.cortex.settings import CORTEX_ENDPOINTS
from products.warehouse_sources.sources.cortex.source import CortexSource
from products.warehouse_sources.sources.sdk import PageNumberPaginator, SinglePagePaginator
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


class _FakeDltResource:
    def __init__(self, name: str, rows: list[dict]) -> None:
        self.name = name
        self._rows = rows

    def add_map(self, mapper: Any) -> "_FakeDltResource":
        self._rows = [mapper(dict(row)) for row in self._rows]
        return self

    def __iter__(self) -> Any:
        return iter(self._rows)


class TestCortexTransport:
    @parameterized.expand(
        [
            ("unauthorized", 401, None, False, "/catalog"),
            ("forbidden_at_create", 403, None, True, "/catalog"),
            ("forbidden_for_schema", 403, "entities", False, "/catalog"),
            ("ok", 200, None, True, "/catalog"),
            ("unexpected", 500, None, False, "/catalog"),
            ("audit_logs_permission", 403, "audit_logs", False, "/audit-logs"),
        ]
    )
    def test_validate_credentials_status_mapping(
        self, _name: str, status_code: int, schema_name: str | None, expected_ok: bool, expected_path: str
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=status_code))) as network:
            is_valid, _message = validate_credentials(api_key="cx_key", schema_name=schema_name)

        assert is_valid is expected_ok
        assert {request.path for request in network.requests_log} == {f"/api/v1{expected_path}"}
        assert {request.param("pageSize") for request in network.requests_log} == {"1"}

    def test_validate_credentials_handles_request_exception(self) -> None:
        with scripted_network(always(requests.exceptions.ConnectionError("boom"))) as network:
            is_valid, message = validate_credentials(api_key="cx_key")

        assert is_valid is False
        assert message is not None and "boom" in message
        assert {request.path for request in network.requests_log} == {"/api/v1/catalog"}

    @parameterized.expand(
        [
            # `includeDrafts` and `includeExpired` both default to false, so leaving them off
            # would silently drop Initiatives from the table.
            (
                "initiatives",
                {"pageSize": 250, "includeDrafts": "true", "includeExpired": "true"},
                PageNumberPaginator,
            ),
            ("team_hierarchies", {}, SinglePagePaginator),
        ]
    )
    def test_get_resource_sends_the_declared_list_params(
        self, name: str, expected_params: dict[str, Any], paginator_type: type
    ) -> None:
        resource = cast(dict[str, Any], get_resource(CORTEX_ENDPOINTS[name]))
        assert resource["endpoint"]["params"] == expected_params
        assert isinstance(resource["endpoint"]["paginator"], paginator_type)

    @parameterized.expand(list(CORTEX_ENDPOINTS.keys()))
    def test_get_resource_matches_declared_primary_key_and_endpoint(self, name: str) -> None:
        config = CORTEX_ENDPOINTS[name]
        resource = cast(dict[str, Any], get_resource(config))
        assert resource["name"] == name
        assert resource["endpoint"]["path"] == config.path

    @patch("products.warehouse_sources.sources.cortex.cortex.rest_api_resource")
    def test_cortex_source_entities_top_level(self, mock_rest_api_resource: Mock) -> None:
        mock_rest_api_resource.return_value = Mock()
        response = cortex_source(api_key="cx_key", endpoint="entities", team_id=1, job_id="job-1")

        assert response.name == "entities"
        assert response.primary_keys == ["id"]
        assert response.sort_mode == "asc"
        assert response.partition_keys is None

    @patch("products.warehouse_sources.sources.cortex.cortex.build_dependent_resource")
    def test_cortex_source_scorecard_scores_fanout_flattens_and_injects_parent_tag(
        self, mock_build_dependent_resource: Mock
    ) -> None:
        # `build_dependent_resource` has already applied its own parent-field rename by the time
        # it returns, so the fake child row carries the renamed `scorecard_tag` (not the raw
        # `_scorecards_tag`); this test only exercises our own `_flatten_scorecard_score` add_map.
        mock_build_dependent_resource.return_value = _FakeDltResource(
            "scorecard_scores",
            [{"service": {"tag": "svc-a", "id": "cid1"}, "scorecard_tag": "scorecard-1"}],
        )

        response = cortex_source(api_key="cx_key", endpoint="scorecard_scores", team_id=1, job_id="job-1")
        rows = list(cast(Any, response.items()))

        assert rows == [
            {
                "service": {"tag": "svc-a", "id": "cid1"},
                "scorecard_tag": "scorecard-1",
                "service_tag": "svc-a",
                "service_id": "cid1",
                "service_name": None,
            }
        ]
        assert response.primary_keys == ["scorecard_tag", "service_tag"]

        kwargs = mock_build_dependent_resource.call_args.kwargs
        assert kwargs["fanout"].parent_name == "scorecards"
        assert kwargs["fanout"].resolve_param == "tag"
        assert kwargs["should_use_incremental_field"] is False
        assert kwargs["db_incremental_field_last_value"] is None
        assert kwargs["child_endpoint_extra"]["data_selector"] == "serviceScores"
        assert isinstance(kwargs["parent_endpoint_extra"]["paginator"], PageNumberPaginator)

    @patch("products.warehouse_sources.sources.cortex.cortex.build_dependent_resource")
    def test_cortex_source_relationships_fanout_flattens_entities(self, mock_build_dependent_resource: Mock) -> None:
        mock_build_dependent_resource.return_value = _FakeDltResource(
            "relationships",
            [
                {
                    "relationshipTypeTag": "depends-on",
                    "sourceEntity": {"tag": "service-a"},
                    "destinationEntity": {"tag": "service-b"},
                }
            ],
        )

        response = cortex_source(api_key="cx_key", endpoint="relationships", team_id=1, job_id="job-1")
        rows = list(cast(Any, response.items()))

        assert rows[0]["source_entity_tag"] == "service-a"
        assert rows[0]["destination_entity_tag"] == "service-b"
        assert response.primary_keys == ["relationship_type_tag", "source_entity_tag", "destination_entity_tag"]

    def test_cortex_source_relationships_fanout_injects_parent_relationship_type_tag(self) -> None:
        result = SourceDriver(CortexSource(), CortexSourceConfig(api_key="cx_key")).run(
            "relationships",
            [
                ScriptedResponse(json={"relationshipTypes": [{"tag": "depends-on"}], "totalPages": 1}),
                ScriptedResponse(
                    json={
                        "relationships": [
                            {
                                "sourceEntity": {"tag": "service-a"},
                                "destinationEntity": {"tag": "service-b"},
                            }
                        ],
                        "totalPages": 1,
                    }
                ),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/v1/relationship-types", "/api/v1/relationships/depends-on"]
        assert result.rows[0]["relationship_type_tag"] == "depends-on"

    @parameterized.expand(
        [
            (
                "packages",
                "packages",
                [{"id": 18, "name": "example-client", "version": "1.0", "packageType": "PYTHON"}],
                [{"id": 18, "name": "example-client", "version": "1.0", "packageType": "PYTHON"}],
            ),
            (
                "current_on_call",
                "integrations/oncall/current",
                [{"current": []}, {"current": [{"provider": "PAGERDUTY", "escalations": []}]}],
                [{"provider": "PAGERDUTY", "escalations": []}],
            ),
        ]
    )
    def test_entity_snapshots_read_unpaginated_children(
        self, schema: str, child_path: str, payload: list[dict[str, Any]], expected_rows: list[dict[str, Any]]
    ) -> None:
        result = SourceDriver(CortexSource(), CortexSourceConfig(api_key="cx_key")).run(
            schema,
            [
                ScriptedResponse(json={"entities": [{"id": "e1", "tag": "retired-service"}], "totalPages": 2}),
                ScriptedResponse(status=404),
                ScriptedResponse(json={"entities": [{"id": "e2", "tag": "services/example"}], "totalPages": 2}),
                ScriptedResponse(json=payload),
            ],
        )

        assert result.raised is None
        assert result.paths == [
            "/api/v1/catalog",
            f"/api/v1/catalog/retired-service/{child_path}",
            "/api/v1/catalog",
            f"/api/v1/catalog/services%2Fexample/{child_path}",
        ]
        assert result.params("page") == ["0", None, "1", None]
        assert result.params("pageSize") == ["250", None, "250", None]
        assert result.rows == [dict(row, entity_id="e2", entity_tag="services/example") for row in expected_rows]

    def test_custom_data_reads_until_an_empty_page_and_serializes_mixed_values(self) -> None:
        result = SourceDriver(CortexSource(), CortexSourceConfig(api_key="cx_key")).run(
            "custom_data",
            [
                ScriptedResponse(json={"entities": [{"id": "e1", "tag": "example"}], "totalPages": 1}),
                ScriptedResponse(json=[{"key": "environment", "value": "test", "source": "YAML"}]),
                ScriptedResponse(json=[{"key": "settings", "value": {"active": True}, "source": "API"}]),
                ScriptedResponse(json=[{"key": "override", "value": None, "source": "API"}]),
                ScriptedResponse(json=[]),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/v1/catalog", *["/api/v1/catalog/example/custom-data"] * 4]
        assert result.params("page") == ["0", "0", "1", "2", "3"]
        assert result.rows == [
            {"entity_id": "e1", "entity_tag": "example", "key": "environment", "value": '"test"', "source": "YAML"},
            {
                "entity_id": "e1",
                "entity_tag": "example",
                "key": "settings",
                "value": '{"active": true}',
                "source": "API",
            },
            {"entity_id": "e1", "entity_tag": "example", "key": "override", "value": "null", "source": "API"},
        ]

    def test_audit_logs_reads_all_pages_and_preserves_identical_entries(self) -> None:
        entry = {
            "action": "UPDATE",
            "objectType": "SERVICE",
            "objectIdentifier": "example",
            "timestamp": "2026-01-01T10:30:00Z",
        }
        result = SourceDriver(CortexSource(), CortexSourceConfig(api_key="cx_key")).run(
            "audit_logs",
            [
                ScriptedResponse(json={"logs": [entry], "page": 0, "total": 2, "totalPages": 2}),
                ScriptedResponse(json={"logs": [entry], "page": 1, "total": 2, "totalPages": 2}),
            ],
        )

        assert result.raised is None
        assert result.paths == ["/api/v1/audit-logs"] * 2
        assert result.params("page") == ["0", "1"]
        assert result.rows == [entry, entry]

    @parameterized.expand(
        [
            ("plain", "payments-api", "payments-api"),
            ("slashes", "/services/payments-api", "%2Fservices%2Fpayments-api"),
            ("space_and_colon", "payments api:v2", "payments%20api%3Av2"),
            ("missing", None, ""),
        ]
    )
    def test_encode_entity_tag_makes_the_tag_addressable(self, _name: str, tag: str | None, expected: str) -> None:
        # Cortex matches a tag exactly as encoded, so an unencoded slash addresses the wrong path.
        assert _encode_entity_tag({"tag": tag})["tag_encoded"] == expected

    @parameterized.expand(
        [
            ("absent", {}, "", ""),
            ("null", {"method": None, "path": None}, "", ""),
            ("present", {"method": "GET", "path": "/2.0/users"}, "GET", "/2.0/users"),
        ]
    )
    def test_normalize_dependency_fills_the_key_columns(
        self, _name: str, item: dict[str, Any], method: str, path: str
    ) -> None:
        normalized = _normalize_dependency(dict(item))
        assert normalized["method"] == method
        assert normalized["path"] == path

    def test_format_cortex_datetime_caps_a_future_cursor_at_now(self) -> None:
        formatted = _format_cortex_datetime(datetime(2999, 1, 1, tzinfo=UTC))
        assert formatted <= datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")

    @parameterized.expand(["custom_events", "deploys", "dependencies", "entity_groups"])
    @patch("products.warehouse_sources.sources.cortex.cortex.build_dependent_resource")
    def test_entity_fanouts_bind_the_encoded_tag(
        self, endpoint: str, mock_build_dependent_resource: Mock, *_: Any
    ) -> None:
        mock_build_dependent_resource.return_value = _FakeDltResource(endpoint, [])

        cortex_source(api_key="cx_key", endpoint=endpoint, team_id=1, job_id="job-1")

        kwargs = mock_build_dependent_resource.call_args.kwargs
        assert kwargs["fanout"].parent_name == "entities"
        assert kwargs["fanout"].resolve_field == "tag_encoded"
        # Without the parent map the derived resolve field never exists on a parent row.
        assert kwargs["parent_data_map"] is _encode_entity_tag

    @patch("products.warehouse_sources.sources.cortex.cortex.build_dependent_resource")
    def test_cortex_source_custom_events_incremental_passes_the_watermark(
        self, mock_build_dependent_resource: Mock
    ) -> None:
        mock_build_dependent_resource.return_value = _FakeDltResource("custom_events", [])

        response = cortex_source(
            api_key="cx_key",
            endpoint="custom_events",
            team_id=1,
            job_id="job-1",
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2024, 3, 1, tzinfo=UTC),
            incremental_field="timestamp",
        )

        kwargs = mock_build_dependent_resource.call_args.kwargs
        assert kwargs["should_use_incremental_field"] is True
        assert kwargs["incremental_field"] == "timestamp"
        assert kwargs["db_incremental_field_last_value"] == datetime(2024, 3, 1, tzinfo=UTC)
        window = kwargs["incremental_config_factory"]("timestamp")
        assert window["start_param"] == "startTime"
        assert window["cursor_path"] == "timestamp"
        # Fan-out rows arrive grouped per entity, so the watermark may only commit once the whole
        # run is done — an asc sync would checkpoint one entity's latest event over every entity
        # it has not reached yet.
        assert response.sort_mode == "desc"

    @patch("products.warehouse_sources.sources.cortex.cortex.build_dependent_resource")
    def test_entity_groups_keys_membership_on_a_column_the_fanout_injects(
        self, mock_build_dependent_resource: Mock
    ) -> None:
        # A group row carries only the group's own tag. If the parent rename stops producing
        # `entity_id`, the key column is never populated and every entity in a group merges
        # onto one row.
        mock_build_dependent_resource.return_value = _FakeDltResource("entity_groups", [{"tag": "tier-1"}])

        response = cortex_source(api_key="cx_key", endpoint="entity_groups", team_id=1, job_id="job-1")

        injected = set(mock_build_dependent_resource.call_args.kwargs["fanout"].parent_field_renames.values())
        assert set(response.primary_keys or []) - {"tag"} <= injected
