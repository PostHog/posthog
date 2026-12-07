from dataclasses import dataclass, field
from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# LlamaCloud API keys are region-specific: a key minted in one region only works
# against that region's host (https://developers.llamaindex.ai/python/cloud/general/regions).
LLAMA_CLOUD_REGIONS: dict[str, str] = {
    "na": "https://api.cloud.llamaindex.ai",
    "eu": "https://api.cloud.eu.llamaindex.ai",
}
DEFAULT_LLAMA_CLOUD_REGION = "na"

# The classify listing caps page_size at 100; the other cursor endpoints don't document a
# maximum, so 100 is safe everywhere.
DEFAULT_PAGE_SIZE = 100

# Jobs commonly transition status (PENDING -> COMPLETED/FAILED) shortly after creation, but
# the API only filters on created_at — so each incremental run re-reads a trailing day of
# rows to pick up those transitions; merge dedupes them on the primary key.
JOB_STATUS_LOOKBACK_SECONDS = 24 * 60 * 60

CREATED_AT_INCREMENTAL: IncrementalField = {
    "label": "created_at",
    "type": IncrementalFieldType.DateTime,
    "field": "created_at",
    "field_type": IncrementalFieldType.DateTime,
}

DAY_INCREMENTAL: IncrementalField = {
    "label": "day",
    "type": IncrementalFieldType.Date,
    "field": "day",
    "field_type": IncrementalFieldType.Date,
}

JOB_ENDPOINT_DESCRIPTION = (
    "Incremental syncs filter on created_at, re-reading a trailing 24h window so recent status "
    "transitions are picked up; status changes to jobs created earlier than that are only "
    "reflected on a full refresh"
)


@dataclass(frozen=True)
class LlamaCloudEndpointConfig:
    name: str
    path: str
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Server-side inclusive lower-bound query param backing incremental syncs
    # (None -> the endpoint has no timestamp filter, full refresh only).
    incremental_param: str | None = None
    partition_key: str | None = None
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    page_size: int = DEFAULT_PAGE_SIZE
    # False for endpoints that return a bare JSON array with no page_token support.
    paginated: bool = True
    # Fan-out endpoints are listed once per row of `parent_endpoint`, passing the parent row's
    # id as `parent_id_param`, and paginate with skip/limit instead of page_token.
    parent_endpoint: str | None = None
    parent_id_param: str | None = None
    # How a fan-out child pages within one parent. `parent_id_param` goes in the path when the
    # path has a matching placeholder, else in the query string.
    fan_out_pagination: Literal["skip_limit", "page_token"] = "skip_limit"
    # /api/v1/beta/usage-metrics requires organization_id; it's resolved at sync time
    # from the key's project (see _resolve_organization_id).
    requires_organization_id: bool = False
    description: str | None = None
    default_incremental_lookback_seconds: int | None = None
    # Allowlist of top-level fields to keep per row. Set for config-style endpoints whose
    # payloads embed third-party credentials in nested config objects — projecting onto the
    # documented, non-sensitive fields keeps secrets out of the warehouse. None imports every field.
    output_fields: frozenset[str] | None = None
    # Whether raw HTTP responses may be captured as anonymized samples. Fail-closed: job and
    # config endpoints can carry customer document content (e.g. `user_metadata`,
    # `extract_result`) or embedded credentials that the name-based sample scrubbers can't
    # catch, so capture is opt-in and only enabled for endpoints whose response schema is
    # limited to safe metadata.
    capture_http_samples: bool = False


LLAMA_CLOUD_ENDPOINTS: dict[str, LlamaCloudEndpointConfig] = {
    "parse_jobs": LlamaCloudEndpointConfig(
        name="parse_jobs",
        path="/api/v2/parse",
        incremental_fields=[CREATED_AT_INCREMENTAL],
        incremental_param="created_at_on_or_after",
        partition_key="created_at",
        description=JOB_ENDPOINT_DESCRIPTION,
        default_incremental_lookback_seconds=JOB_STATUS_LOOKBACK_SECONDS,
    ),
    "extract_jobs": LlamaCloudEndpointConfig(
        name="extract_jobs",
        path="/api/v2/extract",
        incremental_fields=[CREATED_AT_INCREMENTAL],
        incremental_param="created_at_on_or_after",
        partition_key="created_at",
        description=JOB_ENDPOINT_DESCRIPTION,
        default_incremental_lookback_seconds=JOB_STATUS_LOOKBACK_SECONDS,
    ),
    "classify_jobs": LlamaCloudEndpointConfig(
        name="classify_jobs",
        path="/api/v2/classify",
        incremental_fields=[CREATED_AT_INCREMENTAL],
        incremental_param="created_at_on_or_after",
        partition_key="created_at",
        description=JOB_ENDPOINT_DESCRIPTION,
        default_incremental_lookback_seconds=JOB_STATUS_LOOKBACK_SECONDS,
    ),
    "batches": LlamaCloudEndpointConfig(
        name="batches",
        path="/api/v2/batches",
        incremental_fields=[CREATED_AT_INCREMENTAL],
        incremental_param="created_at_on_or_after",
        partition_key="created_at",
        description=JOB_ENDPOINT_DESCRIPTION,
        default_incremental_lookback_seconds=JOB_STATUS_LOOKBACK_SECONDS,
    ),
    "split_jobs": LlamaCloudEndpointConfig(
        name="split_jobs",
        path="/api/v1/split/jobs",
        incremental_fields=[CREATED_AT_INCREMENTAL],
        incremental_param="created_at_on_or_after",
        partition_key="created_at",
        description=JOB_ENDPOINT_DESCRIPTION,
        default_incremental_lookback_seconds=JOB_STATUS_LOOKBACK_SECONDS,
    ),
    "sheets_jobs": LlamaCloudEndpointConfig(
        name="sheets_jobs",
        path="/api/v1/sheets/jobs",
        incremental_fields=[CREATED_AT_INCREMENTAL],
        incremental_param="created_at_on_or_after",
        partition_key="created_at",
        description=JOB_ENDPOINT_DESCRIPTION,
        default_incremental_lookback_seconds=JOB_STATUS_LOOKBACK_SECONDS,
        # Sheets jobs embed webhook credentials (signing secrets, auth headers) under nested
        # `parameters.webhook_configurations`, so import only the documented job metadata
        # (matches canonical_descriptions). Sampling stays off (the fail-closed default).
        output_fields=frozenset(
            {
                "id",
                "created_at",
                "updated_at",
                "project_id",
                "user_id",
                "status",
                "success",
                "file_id",
                "regions",
                "worksheet_metadata",
                "errors",
            }
        ),
    ),
    "projects": LlamaCloudEndpointConfig(
        name="projects",
        path="/api/v2/projects",
        # The projects listing has no timestamp filter, so full refresh only.
        # Response is limited to project metadata (no customer content or credentials), so
        # HTTP sample capture is safe to enable.
        capture_http_samples=True,
    ),
    "pipelines": LlamaCloudEndpointConfig(
        name="pipelines",
        path="/api/v1/pipelines",
        # Returns a bare JSON array with neither pagination nor timestamp filters.
        paginated=False,
        # Pipeline definitions embed nested embedding-provider and data-sink credentials, so
        # import only the documented metadata (matches canonical_descriptions). Sampling stays
        # off (the fail-closed default).
        output_fields=frozenset({"id", "created_at", "updated_at", "name", "project_id", "pipeline_type"}),
    ),
    "files": LlamaCloudEndpointConfig(
        name="files",
        path="/api/v1/beta/files",
        # The files listing has no timestamp filter (last_modified_at is not filterable),
        # so full refresh only.
        # Each file row carries a presigned `download_url` (and form fields) granting access to
        # the private source document, so import only the documented metadata (matches
        # canonical_descriptions). Sampling stays off (the fail-closed default).
        output_fields=frozenset(
            {
                "id",
                "name",
                "external_file_id",
                "file_type",
                "project_id",
                "last_modified_at",
                "expires_at",
                "purpose",
            }
        ),
    ),
    "extraction_agents": LlamaCloudEndpointConfig(
        name="extraction_agents",
        # The /api/v1/extraction/extraction-agents listing is deprecated and unpaginated; this
        # listing returns the same agents with page_token pagination. No timestamp filter.
        path="/api/v1/beta/extraction-agents",
    ),
    "extraction_runs": LlamaCloudEndpointConfig(
        name="extraction_runs",
        path="/api/v1/extraction/runs",
        parent_endpoint="extraction_agents",
        parent_id_param="extraction_agent_id",
        # Runs carry the extracted document content (`data`, `extraction_metadata`) and a nested
        # `file` object, so import only the run metadata. Sampling stays off (the fail-closed default).
        output_fields=frozenset(
            {
                "id",
                "created_at",
                "updated_at",
                "project_id",
                "extraction_agent_id",
                "file_id",
                "job_id",
                "status",
                "error",
                "from_ui",
                "config",
            }
        ),
    ),
    "pipeline_files": LlamaCloudEndpointConfig(
        name="pipeline_files",
        # The /api/v1/pipelines/{pipeline_id}/files2 listing is deprecated; this listing returns the
        # same pipeline files with page_token pagination. No timestamp filter.
        path="/api/v1/beta/pipelines/{pipeline_id}/files",
        parent_endpoint="pipelines",
        parent_id_param="pipeline_id",
        fan_out_pagination="page_token",
        primary_keys=["pipeline_id", "id"],
        # `custom_metadata`, `resource_info` and `permission_info` carry document metadata and
        # access lists copied from the customer's data source, so import only the file metadata.
        # Sampling stays off (the fail-closed default).
        output_fields=frozenset(
            {
                "id",
                "pipeline_id",
                "file_id",
                "data_source_id",
                "project_id",
                "name",
                "external_file_id",
                "file_size",
                "file_type",
                "status",
                "status_updated_at",
                "indexed_page_count",
                "last_modified_at",
                "created_at",
                "updated_at",
            }
        ),
    ),
    "data_sources": LlamaCloudEndpointConfig(
        name="data_sources",
        path="/api/v1/data-sources",
        # Returns a bare JSON array with neither pagination nor timestamp filters.
        paginated=False,
        # `component` holds the connector credentials (storage keys, OAuth tokens), so import only
        # the documented metadata. Sampling stays off (the fail-closed default).
        output_fields=frozenset(
            {"id", "created_at", "updated_at", "name", "source_type", "project_id", "version_metadata"}
        ),
    ),
    "retrievers": LlamaCloudEndpointConfig(
        name="retrievers",
        # The /api/v1/retrievers listing is deprecated and unpaginated; this listing returns the
        # same retrievers with page_token pagination. No timestamp filter.
        path="/api/v1/beta/retrievers",
    ),
    "indexes": LlamaCloudEndpointConfig(
        name="indexes",
        path="/api/v1/indexes",
        # The indexes listing has no timestamp filter, so full refresh only.
    ),
    "chat_sessions": LlamaCloudEndpointConfig(
        name="chat_sessions",
        path="/api/v1/chat",
        # The sessions listing has no timestamp filter, so full refresh only.
        primary_keys=["session_id"],
    ),
    "organizations": LlamaCloudEndpointConfig(
        name="organizations",
        # The /api/v1/organizations listing is unpaginated; this listing returns the same
        # organizations with page_token pagination. No timestamp filter.
        path="/api/v2/organizations",
    ),
    "usage_metrics": LlamaCloudEndpointConfig(
        name="usage_metrics",
        path="/api/v1/beta/usage-metrics",
        incremental_fields=[DAY_INCREMENTAL],
        incremental_param="day_on_or_after",
        requires_organization_id=True,
        # `day_on_or_after` is inclusive, so the boundary day is re-read each run and its
        # still-accumulating totals are updated via merge on the primary key.
        description="Per-day usage and credit consumption aggregates",
        # Response is limited to per-day usage aggregates (no customer content or credentials),
        # so HTTP sample capture is safe to enable.
        capture_http_samples=True,
    ),
}

ENDPOINTS = tuple(LLAMA_CLOUD_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in LLAMA_CLOUD_ENDPOINTS.items()
}
