from dataclasses import field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, frozen

# Every Gemini list returns all its rows from one walk of `pageToken`, so each table is a full
# refresh: no list method has a server-side time filter.


@frozen
class GeminiEndpointConfig:
    name: str
    path: str
    # The key of the rows in the response body. Google omits a repeated field when it is empty,
    # so a project with no rows gets `{}` back.
    data_selector: str
    primary_keys: list[str]
    # The largest `pageSize` that the API reference allows for the list method.
    page_size: int
    # Creation timestamps never change, so they are the only partition keys.
    partition_key: Optional[str] = None
    # An API version for the one table that the pinned version does not list.
    api_version_override: Optional[str] = None
    fanout: Optional[DependentEndpointConfig] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def default_incremental_field(self) -> Optional[str]:
        return None


GEMINI_ENDPOINTS: dict[str, GeminiEndpointConfig] = {
    config.name: config
    for config in [
        GeminiEndpointConfig(
            name="models",
            path="models",
            data_selector="models",
            primary_keys=["name"],
            page_size=1000,
        ),
        GeminiEndpointConfig(
            name="files",
            path="files",
            data_selector="files",
            primary_keys=["name"],
            page_size=100,
            partition_key="createTime",
        ),
        GeminiEndpointConfig(
            name="cached_contents",
            path="cachedContents",
            data_selector="cachedContents",
            primary_keys=["name"],
            page_size=1000,
            partition_key="createTime",
            # Explicit context caching is only in v1beta.
            api_version_override="v1beta",
        ),
        GeminiEndpointConfig(
            name="batches",
            path="batches",
            # batches.list returns long-running operations. The batch is in `metadata`.
            data_selector="operations",
            primary_keys=["name"],
            # The reference gives no maximum. The page token walk skips no rows if the server
            # returns fewer.
            page_size=100,
            partition_key="createTime",
        ),
        GeminiEndpointConfig(
            name="file_search_stores",
            path="fileSearchStores",
            data_selector="fileSearchStores",
            primary_keys=["name"],
            page_size=20,
            partition_key="createTime",
        ),
        GeminiEndpointConfig(
            name="documents",
            # `{file_search_store}` is the store's resource name, `fileSearchStores/<id>`.
            path="{file_search_store}/documents",
            data_selector="documents",
            primary_keys=["file_search_store", "name"],
            page_size=20,
            partition_key="createTime",
            fanout=DependentEndpointConfig(
                parent_name="file_search_stores",
                resolve_param="file_search_store",
                resolve_field="name",
                include_from_parent=["name"],
                parent_field_renames={"name": "file_search_store"},
            ),
        ),
    ]
}

ENDPOINTS = tuple(GEMINI_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {name: [] for name in GEMINI_ENDPOINTS}
