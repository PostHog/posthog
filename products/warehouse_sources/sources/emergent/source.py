from typing import cast

from products.warehouse_sources.sources.emergent._config import EmergentSourceConfig
from products.warehouse_sources.sources.sdk import (
    DataWarehouseSourceCategory,
    FieldType,
    SimpleSource,
    SourceConfig,
    SourceKey,
    SourceRegistry,
    source_key,
)

SOURCE_KEY = "Emergent"


@SourceRegistry.register
class EmergentSource(SimpleSource[EmergentSourceConfig]):
    api_docs_url = "https://help.emergent.sh"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Emergent",
            iconPath="/static/warehouse-sources/emergent/icon.png",
            fields=cast(list[FieldType], []),
            unreleasedSource=True,
        )
