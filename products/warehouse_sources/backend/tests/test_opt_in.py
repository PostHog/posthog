import pytest
from unittest.mock import MagicMock

from posthog.temporal.common.registration import load_registrations

from products.warehouse_sources.backend.routes import register_routes


@pytest.mark.parametrize("enabled", [True, False])
def test_api_routes_exist_only_while_sources_are_on(settings, enabled: bool):
    settings.WAREHOUSE_SOURCES_ENABLED = enabled
    routers = MagicMock()

    register_routes(routers)

    assert routers.projects.register.called is enabled


@pytest.mark.parametrize("enabled", [True, False])
def test_worker_hosts_import_code_only_while_sources_are_on(settings, enabled: bool):
    settings.WAREHOUSE_SOURCES_ENABLED = enabled

    # The uncached function, because the cached result outlives the setting.
    assert ("warehouse_sources" in load_registrations.__wrapped__()) is enabled
