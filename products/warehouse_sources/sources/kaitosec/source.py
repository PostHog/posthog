from typing import cast

from products.warehouse_sources.sources.kaitosec._config import KaitosecSourceConfig
from products.warehouse_sources.sources.sdk import (
    DataWarehouseSourceCategory,
    FieldType,
    SimpleSource,
    SourceConfig,
    SourceKey,
    SourceRegistry,
    source_key,
)

SOURCE_KEY = "Kaitosec"


@SourceRegistry.register
class KaitosecSource(SimpleSource[KaitosecSourceConfig]):
    api_docs_url = "https://docs.kaitosec.app/en/docs/features/api-keys"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            keywords=["grc", "isms"],
            label="KaitoSec",
            iconPath="/static/warehouse-sources/kaitosec/icon.png",
            fields=cast(list[FieldType], []),
            unreleasedSource=True,
        )
