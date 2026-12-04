from dataclasses import field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, PartitionFormat, frozen


@frozen
class CloudinaryEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    # Key the rows sit under in the response envelope. None when the whole body is one row.
    data_key: Optional[str] = None
    params: dict[str, Any] = field(default_factory=dict)
    partition_key: Optional[str] = None
    partition_format: PartitionFormat = "week"


# Cloudinary caps a page at 500 rows and counts every call against an hourly quota, so ask for the
# largest page it allows.
MAX_RESULTS = 500

CLOUDINARY_ENDPOINTS: dict[str, CloudinaryEndpointConfig] = {
    "images": CloudinaryEndpointConfig(
        name="images",
        path="/resources/image",
        data_key="resources",
        primary_keys=["asset_id"],
        params={"max_results": MAX_RESULTS, "context": "true", "tags": "true"},
        partition_key="created_at",
    ),
    "videos": CloudinaryEndpointConfig(
        name="videos",
        path="/resources/video",
        data_key="resources",
        primary_keys=["asset_id"],
        params={"max_results": MAX_RESULTS, "context": "true", "tags": "true"},
        partition_key="created_at",
    ),
    "raw_files": CloudinaryEndpointConfig(
        name="raw_files",
        path="/resources/raw",
        data_key="resources",
        primary_keys=["asset_id"],
        params={"max_results": MAX_RESULTS, "context": "true", "tags": "true"},
        partition_key="created_at",
    ),
    "folders": CloudinaryEndpointConfig(
        name="folders",
        path="/folders",
        data_key="folders",
        primary_keys=["path"],
        params={"max_results": MAX_RESULTS},
    ),
    "transformations": CloudinaryEndpointConfig(
        name="transformations",
        path="/transformations",
        data_key="transformations",
        primary_keys=["name"],
        params={"max_results": MAX_RESULTS},
    ),
    "upload_presets": CloudinaryEndpointConfig(
        name="upload_presets",
        path="/upload_presets",
        data_key="presets",
        primary_keys=["name"],
        params={"max_results": MAX_RESULTS},
    ),
    "subfolders": CloudinaryEndpointConfig(
        name="subfolders",
        path="/folders/{folder}",
        data_key="folders",
        primary_keys=["path"],
        params={"max_results": MAX_RESULTS},
    ),
    "last_access_report_resources": CloudinaryEndpointConfig(
        name="last_access_report_resources",
        path="/resources/last_access_report/{report_id}",
        data_key="resources",
        primary_keys=["report_id", "asset_id"],
        params={"max_results": MAX_RESULTS},
        partition_key="created_at",
    ),
    "tags": CloudinaryEndpointConfig(
        name="tags",
        path="/tags/{resource_type}",
        data_key="tags",
        primary_keys=["resource_type", "tag"],
        params={"max_results": MAX_RESULTS},
    ),
    "metadata_fields": CloudinaryEndpointConfig(
        name="metadata_fields",
        path="/metadata_fields",
        data_key="metadata_fields",
        primary_keys=["external_id"],
    ),
    "metadata_rules": CloudinaryEndpointConfig(
        name="metadata_rules",
        path="/metadata_rules",
        data_key="metadata_rules",
        primary_keys=["external_id"],
    ),
    # People Search is an Assets Enterprise add-on. Without `name_status`, Cloudinary does not document
    # whether unnamed people are included.
    "people": CloudinaryEndpointConfig(
        name="people",
        path="/people",
        data_key="people",
        primary_keys=["id"],
        params={"name_status": "all"},
        partition_key="created_at",
    ),
    "usage": CloudinaryEndpointConfig(
        name="usage",
        path="/usage/{date}",
        primary_keys=["date"],
        partition_key="date",
        partition_format="month",
    ),
}

ENDPOINTS = tuple(CLOUDINARY_ENDPOINTS.keys())

LAST_ACCESS_REPORTS_PATH = "/resources_last_access_reports"

# The tags list is per resource type, so the tags table reads each one.
TAG_RESOURCE_TYPES = ("image", "video", "raw")

# The usage endpoint only answers for dates in the last 3 months, and the shortest 3-month span is 89 days.
USAGE_HISTORY_DAYS = 89
# Cloudinary refreshes usage figures periodically, so an incremental sync re-reads the last few days.
USAGE_RESTATEMENT_DAYS = 2

# Cloudinary's only time filter on the asset lists is `start_at`, which selects on update time while
# the list itself is ordered by creation time. A watermark built on it would skip rows, so the list
# tables are a full refresh until that ordering can be verified against a live account. Usage is
# requested one date at a time, so its date is a real server-side filter.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "usage": [
        {
            "label": "date",
            "type": IncrementalFieldType.Date,
            "field": "date",
            "field_type": IncrementalFieldType.Date,
        }
    ],
}
