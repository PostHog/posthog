from typing import Any

import pytest
from unittest.mock import MagicMock

from parameterized import parameterized

from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import HISTORY_NAMING, LEGACY_HISTORY_NAMING
from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import pin_history_naming
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.history_projection import (
    HistoryProjection,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    SCD2_VALID_FROM_COLUMN_KEY,
)


def _schema(*, naming: Any, valid_from_column: str | None) -> MagicMock:
    config: dict[str, Any] = {}
    if naming is not None:
        pin_history_naming(config, naming)
    if valid_from_column is not None:
        config[SCD2_VALID_FROM_COLUMN_KEY] = valid_from_column
    schema = MagicMock(sync_type_config=config)
    schema.name = "orders"
    return schema


class TestHistoryProjection:
    @parameterized.expand(
        [
            # Without the column every version would start at the run's time, and history would hold no past.
            ("no_version_column", HISTORY_NAMING, None),
            ("no_pinned_naming", None, "updated_at"),
            ("legacy_naming", LEGACY_HISTORY_NAMING, "updated_at"),
        ]
    )
    def test_a_schema_the_projection_cannot_write_is_refused(
        self, _name: str, naming: Any, valid_from_column: str | None
    ) -> None:
        with pytest.raises(ValueError, match="orders"):
            HistoryProjection(_schema(naming=naming, valid_from_column=valid_from_column), MagicMock())

    def test_the_history_table_is_named_from_the_schema(self) -> None:
        projection = HistoryProjection(_schema(naming=HISTORY_NAMING, valid_from_column="UpdatedAt"), MagicMock())

        assert projection.table.resource_name == "orders_history"
        assert projection.staging.resource_name.startswith("orders_history")
