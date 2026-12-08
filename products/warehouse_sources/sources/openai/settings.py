from dataclasses import field
from enum import Enum
from typing import Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, SortMode, frozen


class PaginationType(Enum):
    # Entity list endpoints (users, projects, api_keys, audit_logs, ...) page with an `after`
    # object-id cursor and signal continuation via has_more (+ first_id/last_id in the body).
    CURSOR = "cursor"
    # The usage/costs endpoints page with an opaque `page` token echoed back as `next_page`,
    # alongside has_more. Each page holds time buckets, not rows.
    PAGE = "page"
    # The models list returns every model in one response, with no cursor or limit param.
    SINGLE = "single"


def _datetime_incremental_field(name: str) -> IncrementalField:
    return {
        "label": name,
        "type": IncrementalFieldType.DateTime,
        "field": name,
        "field_type": IncrementalFieldType.DateTime,
    }


@frozen
class OpenAIEndpointConfig:
    name: str
    path: str
    pagination: PaginationType
    primary_keys: list[str]
    # Stable creation-style timestamp used for datetime partitioning. Never an `updated_at`-style
    # field (OpenAI admin entities don't expose one anyway).
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # `supports_incremental` is only ever True where the API exposes a genuine server-side time
    # filter: `start_time` on the usage/costs endpoints and `effective_at[gte]` on audit logs.
    # Entity lists have no updated-since filter, so they are full-refresh only.
    supports_incremental: bool = False
    # Usage/costs buckets get restated as late usage lands, so append would materialize duplicate
    # rows; they are merge-only. Entity lists are full refresh (no append either).
    supports_append: bool = False
    # Usage/costs buckets arrive oldest-first (verified against the API's pagination examples), so
    # the watermark can checkpoint per batch. Audit logs return newest-first with no order param,
    # so they declare "desc" and the pipeline commits the watermark only when the sync completes.
    sort_mode: SortMode = "asc"
    # Report-only: bucket granularity and the dimensions we group each bucket by.
    bucket_width: Optional[str] = None
    group_by: list[str] = field(default_factory=list)
    limit: Optional[int] = None
    # Re-read window (seconds) applied to the incremental watermark by the pipeline before it
    # reaches the source, so each run re-pulls recently-restated buckets. Merge dedupes them on
    # the primary key.
    default_incremental_lookback_seconds: Optional[int] = None
    # Parent-scoped resources have no org-wide list endpoint; they fan out one request per row of
    # the named parent endpoint (e.g. "projects"). `fan_out_parent_key` names both the path
    # placeholder the parent id fills and the column that carries it on each row.
    fan_out_parent: Optional[str] = None
    fan_out_parent_key: Optional[str] = None
    # Extra path placeholders bound from fields of the parent row, as {placeholder: parent field}.
    # A nested resource like eval run output items needs the grandparent id too, which its parent
    # row carries.
    fan_out_extra_path_fields: dict[str, str] = field(default_factory=dict)
    # Extra static query params merged into every request (e.g. include_archived on projects).
    extra_params: dict[str, str] = field(default_factory=dict)
    extra_headers: dict[str, str] = field(default_factory=dict)
    # Platform resources (models, batches, stored completions, evals, fine-tuning, vector stores)
    # reject Admin API keys, so they authenticate with the optional project API key instead.
    requires_project_key: bool = False
    should_sync_default: bool = True


# Each usage endpoint supports every group_by the API documents for it. Requesting the full set
# gives the richest breakdown; unused dimensions come back null and the row's synthesized `id`
# still stays unique across the group_by combination.
_USAGE_GROUP_BY = ["project_id", "user_id", "api_key_id", "model"]
_COMPLETIONS_GROUP_BY = [*_USAGE_GROUP_BY, "batch", "service_tier"]
_IMAGES_GROUP_BY = [*_USAGE_GROUP_BY, "size", "source"]
_WEB_SEARCH_GROUP_BY = [*_USAGE_GROUP_BY, "context_level"]
# Decisions usage also groups by `api_source`, which splits Agents API activity from the rest.
_DECISIONS_GROUP_BY = [*_COMPLETIONS_GROUP_BY, "api_source"]
# File search groups by the vector store it ran against, not the model (there is no model dimension).
_FILE_SEARCH_GROUP_BY = ["project_id", "user_id", "api_key_id", "vector_store_id"]
# The costs endpoint only accepts project_id and line_item. The SDK types also list api_key_id,
# but requesting it makes the live API reject the whole request with a 400.
_COSTS_GROUP_BY = ["project_id", "line_item"]

# For 1d buckets the usage endpoints allow at most 31 buckets per page; costs allows 180.
_USAGE_PAGE_LIMIT = 31
_COSTS_PAGE_LIMIT = 180

# One day of restated buckets is re-pulled on every incremental run. A day's bucket keeps
# accumulating until it closes, so a trailing day covers late arrivals; merge dedupes the overlap
# on the synthesized `id`.
_BUCKET_LOOKBACK_SECONDS = 60 * 60 * 24


def _usage_endpoint(name: str, api_path: str, group_by: list[str]) -> OpenAIEndpointConfig:
    return OpenAIEndpointConfig(
        name=name,
        path=f"/v1/organization/usage/{api_path}",
        pagination=PaginationType.PAGE,
        # `id` is synthesized from the bucket start + every group_by dimension (see openai.py):
        # a non-null, stable key so merge updates a bucket in place as its metrics get restated.
        primary_keys=["id"],
        partition_key="start_time",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("start_time")],
        bucket_width="1d",
        group_by=group_by,
        limit=_USAGE_PAGE_LIMIT,
        default_incremental_lookback_seconds=_BUCKET_LOOKBACK_SECONDS,
    )


OPENAI_ENDPOINTS: dict[str, OpenAIEndpointConfig] = {
    "usage_completions": _usage_endpoint("usage_completions", "completions", _COMPLETIONS_GROUP_BY),
    "usage_embeddings": _usage_endpoint("usage_embeddings", "embeddings", _USAGE_GROUP_BY),
    "usage_moderations": _usage_endpoint("usage_moderations", "moderations", _USAGE_GROUP_BY),
    "usage_images": _usage_endpoint("usage_images", "images", _IMAGES_GROUP_BY),
    "usage_audio_speeches": _usage_endpoint("usage_audio_speeches", "audio_speeches", _USAGE_GROUP_BY),
    "usage_audio_transcriptions": _usage_endpoint(
        "usage_audio_transcriptions", "audio_transcriptions", _USAGE_GROUP_BY
    ),
    "usage_vector_stores": _usage_endpoint("usage_vector_stores", "vector_stores", ["project_id"]),
    "usage_code_interpreter_sessions": _usage_endpoint(
        "usage_code_interpreter_sessions", "code_interpreter_sessions", ["project_id"]
    ),
    "usage_web_search_calls": _usage_endpoint("usage_web_search_calls", "web_search_calls", _WEB_SEARCH_GROUP_BY),
    "usage_file_search_calls": _usage_endpoint("usage_file_search_calls", "file_search_calls", _FILE_SEARCH_GROUP_BY),
    "usage_decisions": _usage_endpoint("usage_decisions", "decisions", _DECISIONS_GROUP_BY),
    "costs": OpenAIEndpointConfig(
        name="costs",
        path="/v1/organization/costs",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="start_time",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("start_time")],
        bucket_width="1d",  # the costs endpoint only supports daily granularity
        group_by=_COSTS_GROUP_BY,
        limit=_COSTS_PAGE_LIMIT,
        default_incremental_lookback_seconds=_BUCKET_LOOKBACK_SECONDS,
    ),
    "projects": OpenAIEndpointConfig(
        name="projects",
        path="/v1/organization/projects",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        # Include archived projects so the dimension table stays complete (archived projects are
        # still referenced by historical usage/cost rows).
        extra_params={"include_archived": "true"},
    ),
    "users": OpenAIEndpointConfig(
        name="users",
        path="/v1/organization/users",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="added_at",
    ),
    "invites": OpenAIEndpointConfig(
        name="invites",
        path="/v1/organization/invites",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="invited_at",
    ),
    "admin_api_keys": OpenAIEndpointConfig(
        name="admin_api_keys",
        path="/v1/organization/admin_api_keys",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
    ),
    # Project-scoped resources fan out one request path per project. Their ids are only documented
    # unique within a project, so the key must carry the project id.
    "project_users": OpenAIEndpointConfig(
        name="project_users",
        path="/v1/organization/projects/{project_id}/users",
        pagination=PaginationType.CURSOR,
        primary_keys=["project_id", "id"],
        partition_key="added_at",
        fan_out_parent="projects",
        fan_out_parent_key="project_id",
    ),
    "project_service_accounts": OpenAIEndpointConfig(
        name="project_service_accounts",
        path="/v1/organization/projects/{project_id}/service_accounts",
        pagination=PaginationType.CURSOR,
        primary_keys=["project_id", "id"],
        partition_key="created_at",
        fan_out_parent="projects",
        fan_out_parent_key="project_id",
    ),
    "project_api_keys": OpenAIEndpointConfig(
        name="project_api_keys",
        path="/v1/organization/projects/{project_id}/api_keys",
        pagination=PaginationType.CURSOR,
        primary_keys=["project_id", "id"],
        partition_key="created_at",
        fan_out_parent="projects",
        fan_out_parent_key="project_id",
    ),
    "project_rate_limits": OpenAIEndpointConfig(
        name="project_rate_limits",
        path="/v1/organization/projects/{project_id}/rate_limits",
        pagination=PaginationType.CURSOR,
        primary_keys=["project_id", "id"],
        fan_out_parent="projects",
        fan_out_parent_key="project_id",
    ),
    # Project group memberships carry no `id`; the group id is unique within a project.
    "project_groups": OpenAIEndpointConfig(
        name="project_groups",
        path="/v1/organization/projects/{project_id}/groups",
        pagination=PaginationType.CURSOR,
        primary_keys=["project_id", "group_id"],
        partition_key="created_at",
        fan_out_parent="projects",
        fan_out_parent_key="project_id",
    ),
    "groups": OpenAIEndpointConfig(
        name="groups",
        path="/v1/organization/groups",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
    ),
    "group_users": OpenAIEndpointConfig(
        name="group_users",
        path="/v1/organization/groups/{group_id}/users",
        pagination=PaginationType.CURSOR,
        primary_keys=["group_id", "id"],
        fan_out_parent="groups",
        fan_out_parent_key="group_id",
    ),
    "roles": OpenAIEndpointConfig(
        name="roles",
        path="/v1/organization/roles",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
    ),
    # Role assignments carry a nullable `created_at`, so there is no stable partition key.
    "user_roles": OpenAIEndpointConfig(
        name="user_roles",
        path="/v1/organization/users/{user_id}/roles",
        pagination=PaginationType.CURSOR,
        primary_keys=["user_id", "id"],
        fan_out_parent="users",
        fan_out_parent_key="user_id",
    ),
    "audit_logs": OpenAIEndpointConfig(
        name="audit_logs",
        path="/v1/organization/audit_logs",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="effective_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("effective_at")],
        # Audit logs return newest-first and expose no order param, so the pipeline must not
        # checkpoint the watermark per batch — "desc" defers the commit to sync completion.
        sort_mode="desc",
    ),
    # Platform resources are scoped to the project the project API key belongs to. None of them has
    # a server-side time filter, so they are full refresh only. They are off by default because the
    # project API key is optional.
    "models": OpenAIEndpointConfig(
        name="models",
        path="/v1/models",
        pagination=PaginationType.SINGLE,
        primary_keys=["id"],
        requires_project_key=True,
        should_sync_default=False,
    ),
    # Lists only completions created with `store: true`.
    "chat_completions": OpenAIEndpointConfig(
        name="chat_completions",
        path="/v1/chat/completions",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created",
        extra_params={"order": "asc"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    "batches": OpenAIEndpointConfig(
        name="batches",
        path="/v1/batches",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        requires_project_key=True,
        should_sync_default=False,
    ),
    "evals": OpenAIEndpointConfig(
        name="evals",
        path="/v1/evals",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        extra_params={"order": "asc", "order_by": "created_at"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    "eval_runs": OpenAIEndpointConfig(
        name="eval_runs",
        path="/v1/evals/{eval_id}/runs",
        pagination=PaginationType.CURSOR,
        primary_keys=["eval_id", "id"],
        partition_key="created_at",
        fan_out_parent="evals",
        fan_out_parent_key="eval_id",
        extra_params={"order": "asc"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    "eval_run_output_items": OpenAIEndpointConfig(
        name="eval_run_output_items",
        path="/v1/evals/{eval_id}/runs/{run_id}/output_items",
        pagination=PaginationType.CURSOR,
        primary_keys=["run_id", "id"],
        partition_key="created_at",
        fan_out_parent="eval_runs",
        fan_out_parent_key="run_id",
        fan_out_extra_path_fields={"eval_id": "eval_id"},
        extra_params={"order": "asc"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    # One request per stored completion, so it is off by default like every platform table.
    "chat_completion_messages": OpenAIEndpointConfig(
        name="chat_completion_messages",
        path="/v1/chat/completions/{completion_id}/messages",
        pagination=PaginationType.CURSOR,
        primary_keys=["completion_id", "id"],
        fan_out_parent="chat_completions",
        fan_out_parent_key="completion_id",
        extra_params={"order": "asc"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    "fine_tuning_jobs": OpenAIEndpointConfig(
        name="fine_tuning_jobs",
        path="/v1/fine_tuning/jobs",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        requires_project_key=True,
        should_sync_default=False,
    ),
    "fine_tuning_job_events": OpenAIEndpointConfig(
        name="fine_tuning_job_events",
        path="/v1/fine_tuning/jobs/{fine_tuning_job_id}/events",
        pagination=PaginationType.CURSOR,
        primary_keys=["fine_tuning_job_id", "id"],
        partition_key="created_at",
        fan_out_parent="fine_tuning_jobs",
        fan_out_parent_key="fine_tuning_job_id",
        requires_project_key=True,
        should_sync_default=False,
    ),
    "fine_tuning_job_checkpoints": OpenAIEndpointConfig(
        name="fine_tuning_job_checkpoints",
        path="/v1/fine_tuning/jobs/{fine_tuning_job_id}/checkpoints",
        pagination=PaginationType.CURSOR,
        primary_keys=["fine_tuning_job_id", "id"],
        partition_key="created_at",
        fan_out_parent="fine_tuning_jobs",
        fan_out_parent_key="fine_tuning_job_id",
        requires_project_key=True,
        should_sync_default=False,
    ),
    "vector_stores": OpenAIEndpointConfig(
        name="vector_stores",
        path="/v1/vector_stores",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        extra_params={"order": "asc"},
        # The official SDKs still send this header on every vector store request.
        extra_headers={"OpenAI-Beta": "assistants=v2"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    # File ids are documented unique only within their vector store.
    "vector_store_files": OpenAIEndpointConfig(
        name="vector_store_files",
        path="/v1/vector_stores/{vector_store_id}/files",
        pagination=PaginationType.CURSOR,
        primary_keys=["vector_store_id", "id"],
        partition_key="created_at",
        fan_out_parent="vector_stores",
        fan_out_parent_key="vector_store_id",
        extra_params={"order": "asc"},
        extra_headers={"OpenAI-Beta": "assistants=v2"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    "files": OpenAIEndpointConfig(
        name="files",
        path="/v1/files",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        extra_params={"order": "asc"},
        requires_project_key=True,
        should_sync_default=False,
    ),
    # The official SDKs send this beta header on every agent session request.
    "agent_sessions": OpenAIEndpointConfig(
        name="agent_sessions",
        path="/v1/agents/sessions",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        extra_params={"order": "asc"},
        extra_headers={"OpenAI-Beta": "agents=v1"},
        requires_project_key=True,
        should_sync_default=False,
    ),
}

ENDPOINTS = tuple(OPENAI_ENDPOINTS.keys())

# Path prefixes of the endpoints that authenticate with the project API key.
PROJECT_KEY_PATHS = tuple(
    sorted(
        {config.path.split("{")[0].rstrip("/") for config in OPENAI_ENDPOINTS.values() if config.requires_project_key}
    )
)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in OPENAI_ENDPOINTS.items()
}
