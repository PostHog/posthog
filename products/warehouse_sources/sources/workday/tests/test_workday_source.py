from typing import Optional, cast

import pytest
from unittest import mock

from products.warehouse_sources.sources.sdk import ResumableSourceManager, SourceInputs
from products.warehouse_sources.sources.workday._config import WorkdaySourceConfig
from products.warehouse_sources.sources.workday.source import WorkdaySource
from products.warehouse_sources.sources.workday.workday import WorkdayResumeConfig

SOURCE_MODULE = "products.warehouse_sources.sources.workday.source"


def _config() -> WorkdaySourceConfig:
    return WorkdaySourceConfig(
        hostname="wd2-impl-services1.workday.com",
        tenant="acme_pt1",
        client_id="client",
        client_secret="secret",
        refresh_token="refresh",
    )


class TestWorkdaySource:
    def setup_method(self) -> None:
        self.source = WorkdaySource()
        self.team_id = 123
        self.config = _config()

    def test_hostname_is_a_connection_host_field(self) -> None:
        # Retargeting the hostname must force the client secret / refresh token to be re-entered,
        # otherwise the preserved secrets would be replayed at an attacker-chosen host.
        assert self.source.connection_host_fields == ["hostname"]

    @pytest.mark.parametrize(
        "mock_return",
        [(True, None), (False, "Invalid Workday hostname")],
    )
    def test_validate_credentials_passes_through(self, mock_return: tuple[bool, Optional[str]]) -> None:
        with mock.patch(f"{SOURCE_MODULE}.validate_workday_credentials", return_value=mock_return) as validate:
            assert self.source.validate_credentials(self.config, self.team_id) == mock_return

        kwargs = validate.call_args.kwargs
        assert kwargs["hostname"] == "wd2-impl-services1.workday.com"
        assert kwargs["tenant"] == "acme_pt1"
        assert kwargs["team_id"] == self.team_id
        assert kwargs["schema_name"] is None
        # An unpinned source falls back to the declared default staffing version.
        assert kwargs["staffing_version"] == "v7"

    def test_source_for_pipeline_plumbs_inputs(self) -> None:
        inputs = mock.MagicMock()
        inputs.schema_name = "job_profiles"
        inputs.team_id = 7
        inputs.job_id = "job-1"
        inputs.api_version = None
        manager = cast(ResumableSourceManager[WorkdayResumeConfig], mock.MagicMock())

        with mock.patch(f"{SOURCE_MODULE}.workday_source") as source_fn:
            self.source.source_for_pipeline(self.config, manager, cast(SourceInputs, inputs))

        kwargs = source_fn.call_args.kwargs
        assert kwargs["endpoint"] == "job_profiles"
        assert kwargs["team_id"] == 7
        assert kwargs["job_id"] == "job-1"
        assert kwargs["staffing_version"] == "v7"
        assert kwargs["client_secret"] == "secret"
        assert kwargs["resumable_source_manager"] is manager

    @pytest.mark.parametrize(
        "name, should_sync_default",
        [
            # These need a scope or a security domain beyond what the workers listing needs, so a
            # source that passed validation must not queue them on its own.
            ("worker_organizations", False),
            ("worker_time_off_entries", False),
            ("supervisory_organization_members", False),
            ("worker_service_dates", False),
            ("workers", True),
        ],
    )
    def test_extra_scope_tables_are_listed_but_start_off(self, name: str, should_sync_default: bool) -> None:
        schemas = {schema.name: schema for schema in self.source.get_schemas(self.config, self.team_id)}

        assert schemas[name].should_sync_default is should_sync_default
