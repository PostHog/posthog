from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, IncrementalFieldType


@dataclass(frozen=False)
class ShutterstockEndpointConfig:
    name: str
    # Path under https://api.shutterstock.com.
    path: str
    incremental_fields: list[IncrementalField]
    # Zero selects a single unpaginated response.
    page_size: int = 0
    # Stable datetime field used for datetime partitioning. Only set where the field is
    # present on every row (never a mutable `updated_*` field — those rewrite partitions).
    partition_key: Optional[str] = None
    # Cursor field the API's `start_date` server-side filter narrows on. When set, the
    # request also passes `sort=oldest` so rows arrive in ascending cursor order and the
    # incremental watermark advances correctly.
    cursor_field: Optional[str] = None
    # True only where Shutterstock exposes a genuine server-side `start_date` filter.
    supports_incremental: bool = False
    # OAuth scope needed by this endpoint. Endpoints with a scope require an OAuth access
    # token; the consumer key/secret (HTTP Basic) auth method cannot reach them.
    required_scope: Optional[str] = None
    # For the `updated` feeds: with no `start_date` the API defaults to a 1-hour interval,
    # so the first sync bounds its window to this many days back instead.
    default_lookback_days: Optional[int] = None
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    fanout: DependentEndpointConfig | None = None
    string_rows: bool = False

    @property
    def default_incremental_field(self) -> str | None:
        return self.cursor_field


# Shutterstock v2 REST API (https://api-reference.shutterstock.com/).
#
# Catalog-wide search endpoints are deliberately excluded: they enumerate Shutterstock's
# whole media library, not the customer's account data. Incremental support is set only
# for resources that document a server-side `start_date` filter narrowing on a stable
# timestamp (`updated` feeds -> updated_time, license history -> download_time); those
# endpoints also accept `sort=oldest` for ascending cursor order. Everything else is
# full refresh.
SHUTTERSTOCK_ENDPOINTS: dict[str, ShutterstockEndpointConfig] = {
    "image_categories": ShutterstockEndpointConfig(
        name="image_categories",
        path="/v2/images/categories",
        incremental_fields=[],
    ),
    "video_categories": ShutterstockEndpointConfig(
        name="video_categories",
        path="/v2/videos/categories",
        incremental_fields=[],
    ),
    "images_updated": ShutterstockEndpointConfig(
        name="images_updated",
        path="/v2/images/updated",
        page_size=500,
        cursor_field="updated_time",
        supports_incremental=True,
        default_lookback_days=30,
        incremental_fields=[
            {
                "label": "updated_time",
                "type": IncrementalFieldType.DateTime,
                "field": "updated_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "videos_updated": ShutterstockEndpointConfig(
        name="videos_updated",
        path="/v2/videos/updated",
        page_size=500,
        cursor_field="updated_time",
        supports_incremental=True,
        default_lookback_days=30,
        incremental_fields=[
            {
                "label": "updated_time",
                "type": IncrementalFieldType.DateTime,
                "field": "updated_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "image_collections": ShutterstockEndpointConfig(
        name="image_collections",
        path="/v2/images/collections",
        page_size=100,
        required_scope="collections.view",
        incremental_fields=[],
    ),
    "video_collections": ShutterstockEndpointConfig(
        name="video_collections",
        path="/v2/videos/collections",
        page_size=100,
        required_scope="collections.view",
        incremental_fields=[],
    ),
    "image_collection_items": ShutterstockEndpointConfig(
        name="image_collection_items",
        path="/v2/images/collections/{id}/items",
        page_size=150,
        required_scope="collections.view",
        incremental_fields=[],
        primary_keys=["collection_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="image_collections",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "collection_id"},
        ),
    ),
    "video_collection_items": ShutterstockEndpointConfig(
        name="video_collection_items",
        path="/v2/videos/collections/{id}/items",
        page_size=150,
        required_scope="collections.view",
        incremental_fields=[],
        primary_keys=["collection_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="video_collections",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "collection_id"},
        ),
    ),
    "image_licenses": ShutterstockEndpointConfig(
        name="image_licenses",
        path="/v2/images/licenses",
        page_size=200,
        partition_key="download_time",
        cursor_field="download_time",
        supports_incremental=True,
        required_scope="licenses.view",
        incremental_fields=[
            {
                "label": "download_time",
                "type": IncrementalFieldType.DateTime,
                "field": "download_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "video_licenses": ShutterstockEndpointConfig(
        name="video_licenses",
        path="/v2/videos/licenses",
        page_size=200,
        partition_key="download_time",
        cursor_field="download_time",
        supports_incremental=True,
        required_scope="licenses.view",
        incremental_fields=[
            {
                "label": "download_time",
                "type": IncrementalFieldType.DateTime,
                "field": "download_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "subscriptions": ShutterstockEndpointConfig(
        name="subscriptions",
        path="/v2/user/subscriptions",
        required_scope="purchases.view",
        incremental_fields=[],
    ),
    "audio_licenses": ShutterstockEndpointConfig(
        name="audio_licenses",
        path="/v2/audio/licenses",
        page_size=200,
        partition_key="download_time",
        cursor_field="download_time",
        supports_incremental=True,
        required_scope="licenses.view",
        incremental_fields=[
            {
                "label": "download_time",
                "type": IncrementalFieldType.DateTime,
                "field": "download_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "sfx_licenses": ShutterstockEndpointConfig(
        name="sfx_licenses",
        path="/v2/sfx/licenses",
        page_size=200,
        partition_key="download_time",
        cursor_field="download_time",
        supports_incremental=True,
        required_scope="licenses.view",
        incremental_fields=[
            {
                "label": "download_time",
                "type": IncrementalFieldType.DateTime,
                "field": "download_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "editorial_image_licenses": ShutterstockEndpointConfig(
        name="editorial_image_licenses",
        path="/v2/editorial/images/licenses",
        page_size=200,
        partition_key="download_time",
        cursor_field="download_time",
        supports_incremental=True,
        required_scope="licenses.view",
        incremental_fields=[
            {
                "label": "download_time",
                "type": IncrementalFieldType.DateTime,
                "field": "download_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "editorial_video_licenses": ShutterstockEndpointConfig(
        name="editorial_video_licenses",
        path="/v2/editorial/videos/licenses",
        page_size=200,
        partition_key="download_time",
        cursor_field="download_time",
        supports_incremental=True,
        required_scope="licenses.view",
        incremental_fields=[
            {
                "label": "download_time",
                "type": IncrementalFieldType.DateTime,
                "field": "download_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "audio_collections": ShutterstockEndpointConfig(
        name="audio_collections",
        path="/v2/audio/collections",
        page_size=100,
        required_scope="collections.view",
        incremental_fields=[],
    ),
    "audio_collection_items": ShutterstockEndpointConfig(
        name="audio_collection_items",
        path="/v2/audio/collections/{id}/items",
        page_size=150,
        required_scope="collections.view",
        incremental_fields=[],
        primary_keys=["collection_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="audio_collections",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "collection_id"},
        ),
    ),
    "audio_genres": ShutterstockEndpointConfig(
        name="audio_genres",
        path="/v2/audio/genres",
        incremental_fields=[],
        primary_keys=["name"],
        string_rows=True,
    ),
    "audio_instruments": ShutterstockEndpointConfig(
        name="audio_instruments",
        path="/v2/audio/instruments",
        incremental_fields=[],
        primary_keys=["name"],
        string_rows=True,
    ),
    "audio_moods": ShutterstockEndpointConfig(
        name="audio_moods",
        path="/v2/audio/moods",
        incremental_fields=[],
        primary_keys=["name"],
        string_rows=True,
    ),
}

ENDPOINTS = tuple(SHUTTERSTOCK_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in SHUTTERSTOCK_ENDPOINTS.items()
}
