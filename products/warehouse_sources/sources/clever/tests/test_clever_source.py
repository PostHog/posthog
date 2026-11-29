from unittest.mock import MagicMock, patch

from parameterized import parameterized

from products.warehouse_sources.sources.clever import source as source_module
from products.warehouse_sources.sources.clever._config import CleverSourceConfig
from products.warehouse_sources.sources.clever.settings import CLEVER_API_VERSION_V3_0, CLEVER_API_VERSION_V3_1
from products.warehouse_sources.sources.clever.source import CleverSource
from products.warehouse_sources.sources.sdk import SourceInputs
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network


def _inputs(
    schema_name: str = "Districts",
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: object = None,
    api_version: str | None = None,
) -> SourceInputs:
    return SourceInputs(
        schema_name=schema_name,
        schema_id="schema-id",
        source_id="source-id",
        team_id=1,
        should_use_incremental_field=should_use_incremental_field,
        db_incremental_field_last_value=db_incremental_field_last_value,
        db_incremental_field_earliest_value=None,
        incremental_field=None,
        incremental_field_type=None,
        job_id="job-id",
        logger=MagicMock(),
        reset_pipeline=False,
        api_version=api_version,
    )


class TestCleverSource:
    def setup_method(self) -> None:
        self.source = CleverSource()
        self.config = CleverSourceConfig(bearer_token="test-token")

    def _driver(self) -> SourceDriver:
        return SourceDriver(self.source, self.config)

    @parameterized.expand(
        [
            # Clever's entity endpoints have no server-side timestamp filter: full refresh only.
            ("Districts", False, False),
            ("Schools", False, False),
            ("Users", False, False),
            ("Sections", False, False),
            ("Courses", False, False),
            ("Terms", False, False),
            ("Contacts", False, False),
            ("Resources", False, False),
            ("ResourceUsers", False, False),
            ("CourseResources", False, False),
            ("SectionResources", False, False),
            # /events is a real delta feed with a stable id cursor.
            ("Events", True, True),
        ]
    )
    def test_get_schemas_sync_modes(self, endpoint: str, supports_incremental: bool, supports_append: bool) -> None:
        schema = next(s for s in self.source.get_schemas(self.config, team_id=1) if s.name == endpoint)
        assert schema.supports_incremental == supports_incremental
        assert schema.supports_append == supports_append

    def test_source_for_pipeline_passes_config_and_incremental_state(self) -> None:
        inputs = _inputs(
            schema_name="Events",
            should_use_incremental_field=True,
            db_incremental_field_last_value="evt-123",
        )
        manager = MagicMock()
        with patch.object(source_module, "clever_source") as mock_source:
            self.source.source_for_pipeline(self.config, manager, inputs)

        kwargs = mock_source.call_args.kwargs
        assert kwargs["bearer_token"] == "test-token"
        assert kwargs["endpoint"] == "Events"
        assert kwargs["resumable_source_manager"] is manager
        assert kwargs["should_use_incremental_field"] is True
        assert kwargs["db_incremental_field_last_value"] == "evt-123"

    def test_new_sources_default_to_v3_1(self) -> None:
        assert self.source.supported_versions == (CLEVER_API_VERSION_V3_0, CLEVER_API_VERSION_V3_1)
        assert self.source.default_version == CLEVER_API_VERSION_V3_1

    @parameterized.expand(
        [
            ("pinned_v3_0", CLEVER_API_VERSION_V3_0, CLEVER_API_VERSION_V3_0),
            ("pinned_v3_1", CLEVER_API_VERSION_V3_1, CLEVER_API_VERSION_V3_1),
            ("unpinned", None, CLEVER_API_VERSION_V3_1),
        ]
    )
    def test_source_for_pipeline_passes_resolved_api_version(
        self, _name: str, pinned: str | None, expected: str
    ) -> None:
        result = self._driver().run("Districts", [ScriptedResponse(json={"data": [], "links": []})], api_version=pinned)

        assert result.raised is None
        assert result.paths == [f"/{expected}/districts"]

    @parameterized.expand(
        [
            ("pinned_v3_0", CLEVER_API_VERSION_V3_0, CLEVER_API_VERSION_V3_0),
            ("pinned_v3_1", CLEVER_API_VERSION_V3_1, CLEVER_API_VERSION_V3_1),
            ("pre_creation", None, CLEVER_API_VERSION_V3_1),
        ]
    )
    def test_validate_credentials_uses_resolved_api_version(
        self, _name: str, pinned: str | None, expected: str
    ) -> None:
        with scripted_network([ScriptedResponse(status=200)]) as network:
            result = self.source.validate_credentials(self.config, team_id=1, api_version=pinned)

        assert result == (True, None)
        assert network.requests_log[0].path == f"/{expected}/districts"
        assert network.requests_log[0].headers["authorization"] == "Bearer test-token"

    @parameterized.expand(
        [
            ("Districts", None, ["id"], "asc"),
            ("Schools", "created", ["id"], "asc"),
            ("Users", "created", ["id"], "asc"),
            ("Sections", "created", ["id"], "asc"),
            ("Courses", None, ["id"], "asc"),
            ("Terms", None, ["id"], "asc"),
            ("Contacts", "created", ["id"], "asc"),
            ("Events", "created", ["id"], "asc"),
            ("Resources", "created", ["id"], "asc"),
            # One child row can belong to many parents, so the parent id is part of the key.
            ("ResourceUsers", "created", ["resource", "id"], None),
            ("CourseResources", "created", ["course", "id"], None),
            ("SectionResources", "created", ["section", "id"], None),
        ]
    )
    def test_source_for_pipeline_partitions_on_the_stable_created_field(
        self,
        endpoint: str,
        expected_partition_key: str | None,
        expected_primary_keys: list[str],
        expected_sort_mode: str | None,
    ) -> None:
        result = self._driver().run(endpoint, [ScriptedResponse(json={"data": [], "links": []})])

        assert result.raised is None
        response = result.response
        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == expected_primary_keys
        assert response.sort_mode == expected_sort_mode
        if expected_partition_key is None:
            assert response.partition_keys is None
            assert response.partition_mode is None
        else:
            assert response.partition_keys == [expected_partition_key]
            assert response.partition_mode == "datetime"
