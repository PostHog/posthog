import pytest
from unittest.mock import patch


@pytest.fixture(autouse=True)
def _change_positions_flag_off():
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.cdc.activities.is_source_flag_enabled",
        return_value=False,
    ):
        yield
