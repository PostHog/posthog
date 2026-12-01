from dataclasses import dataclass, field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, incremental_field

# Tally is a single-tenant API — no per-account subdomain.
TALLY_BASE_URL = "https://api.tally.so"

# The API is date-versioned. Without this header the response shape is governed by whatever version
# the API key happened to be created against (the 2025-02-01 release turned /forms from a bare array
# into a paginated envelope), so every request pins it explicitly.
TALLY_VERSION_HEADER = "tally-version"
TALLY_API_VERSION_2025_02_01 = "2025-02-01"
# Read endpoints keep their paths, pagination and envelopes. The breaking changes up to this date
# hit write endpoints only. The changelog lists later dates (2026-10-26, 2026-10-27), but the API
# rejects them as a `tally-version` value with a 400, so the newest accepted date is pinned.
TALLY_API_VERSION_2026_08_04 = "2026-08-04"

# /forms and /forms/{formId}/submissions both cap `limit` at 500. Tally allows 100 requests per
# minute and submissions are fetched once per form, so the largest page keeps the fan-out cheap.
FORMS_PAGE_SIZE = 500
SUBMISSIONS_PAGE_SIZE = 500
# /webhooks caps `limit` at 100.
WEBHOOKS_PAGE_SIZE = 100

# `filter` values accepted by /forms/{formId}/submissions. Typed as literals so they stay
# assignment-compatible with the generated config field.
SUBMISSION_FILTER_COMPLETED: Literal["completed"] = "completed"
SUBMISSION_FILTER_ALL: Literal["all"] = "all"

# Every /forms/{formId}/analytics/* endpoint requires a `period`. The whole-lifetime window is the
# only one that makes a full-refresh table self-contained rather than a moving slice, so every sync
# recomputes it in full.
FORM_ANALYTICS_PERIOD = "all"

# How a response body becomes rows, for endpoints whose body is not already a row or a row array.
# "time_series": `data` maps each time bucket to its counts, one row per bucket.
# "dimensions": each breakdown (source, browser, ...) maps a value to its visit count, one row per pair.
# "drop_off": `data` lists the questions, one row per question with the body's data window merged in.
RowShape = Literal["time_series", "dimensions", "drop_off"]

# The breakdowns Tally documents on /analytics/dimensions. Other dict-valued keys are kept as new
# breakdowns, and scalar keys are ignored, so an additive field does not break the table.
FORM_ANALYTICS_DIMENSIONS = ("source", "browser", "os", "device", "country", "city", "language")

# A shape error from the analytics row shapers starts with this text. It is listed as non-retryable,
# because every retry gets the same body.
SHAPE_ERROR_MARKER = "response did not have the expected shape"


@dataclass(frozen=False)
class TallyEndpointConfig:
    name: str
    path: str
    # jsonpath to the row array. Tally wraps rows under a per-endpoint key rather than a shared one.
    data_selector: str
    # Read by the fan-out helper for the parent/child `limit`; ignored when `page_size_param` is None.
    page_size: int = FORMS_PAGE_SIZE
    # Query param carrying the page size, or None for endpoints that document no page-size param.
    page_size_param: Optional[str] = "limit"
    # False for endpoints that return the whole collection in one response.
    paginated: bool = True
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Stable creation timestamp used to partition the Delta table — never a mutable field.
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    default_incremental_field: Optional[str] = None
    sort_mode: Literal["asc", "desc"] = "asc"
    fanout: Optional[DependentEndpointConfig] = None
    # Response fields nulled out before rows are written — secret material we must never persist.
    redact_fields: tuple[str, ...] = ()
    # Whether responses may be retained as HTTP samples. False for endpoints whose bodies carry
    # secrets the name-based sample scrubbers can't recognise.
    capture_samples: bool = True
    row_shape: Optional[RowShape] = None


def _forms_fanout(
    parent_params: Optional[dict[str, object]] = None,
    child_params: Optional[dict[str, object]] = None,
) -> DependentEndpointConfig:
    # Child rows already carry `formId`, but injecting the parent id guarantees the composite
    # primary key's column exists even if a future response shape drops it.
    return DependentEndpointConfig(
        parent_name="forms",
        resolve_param="formId",
        resolve_field="id",
        include_from_parent=["id"],
        parent_field_renames={"id": "formId"},
        parent_params=dict(parent_params or {}),
        child_params=dict(child_params or {}),
    )


def _workspaces_fanout() -> DependentEndpointConfig:
    # Folders are listed per workspace, and a folder id is only documented as unique within its
    # workspace, so the parent workspace is part of the key. The row already carries `workspaceId`,
    # but injecting the parent id guarantees the key column exists even if the shape drops it.
    return DependentEndpointConfig(
        parent_name="workspaces",
        resolve_param="workspaceId",
        resolve_field="id",
        include_from_parent=["id"],
        parent_field_renames={"id": "workspaceId"},
    )


TALLY_ENDPOINTS: dict[str, TallyEndpointConfig] = {
    "workspaces": TallyEndpointConfig(
        name="workspaces",
        path="/workspaces",
        data_selector="items",
        # /workspaces documents `page` only, so no page-size param is sent.
        page_size_param=None,
        partition_key="createdAt",
    ),
    "forms": TallyEndpointConfig(
        name="forms",
        path="/forms",
        data_selector="items",
        page_size=FORMS_PAGE_SIZE,
        partition_key="createdAt",
    ),
    # One request per form. Questions are what make the submission `responses` readable — answers
    # are keyed by question id, so without this table the submissions rows are opaque.
    "questions": TallyEndpointConfig(
        name="questions",
        path="/forms/{formId}/questions",
        data_selector="questions",
        # The endpoint returns every question in one unpaginated response and documents no params.
        page_size_param=None,
        paginated=False,
        # A question id is only unique within its form.
        primary_keys=["formId", "id"],
        partition_key="createdAt",
        # The fan-out helper applies one page-size param to parent and child alike, and the child
        # takes none — so the parent's page size is passed as an explicit parent param instead.
        fanout=_forms_fanout(parent_params={"limit": FORMS_PAGE_SIZE}),
    ),
    # The main fact table: one row per submission, with its answers nested under `responses`.
    "submissions": TallyEndpointConfig(
        name="submissions",
        path="/forms/{formId}/submissions",
        data_selector="submissions",
        page_size=SUBMISSIONS_PAGE_SIZE,
        # Tally documents the submission id as the id of a submission within a form, so the parent
        # form is part of the key — the table aggregates submissions across every form.
        primary_keys=["formId", "id"],
        partition_key="submittedAt",
        incremental_fields=[incremental_field("submittedAt")],
        default_incremental_field="submittedAt",
        # Tally documents no sort order for submissions, and the table interleaves one form's
        # history after another's, so the stream is not globally ascending. "desc" makes the
        # pipeline hold the watermark until the whole sync finishes instead of advancing it
        # per batch, which would strand the forms that had not been read yet.
        sort_mode="desc",
        fanout=_forms_fanout(),
    ),
    # Webhook configs carry the signing secret and any custom auth headers — credentials that would
    # let anyone with warehouse read access forge signed deliveries or reuse embedded tokens. Null
    # them before they land, and keep the raw responses out of HTTP sample capture entirely.
    "webhooks": TallyEndpointConfig(
        name="webhooks",
        path="/webhooks",
        data_selector="webhooks",
        page_size=WEBHOOKS_PAGE_SIZE,
        partition_key="createdAt",
        redact_fields=("signingSecret", "httpHeaders"),
        capture_samples=False,
    ),
    # One request per workspace. Folders organize a workspace's forms; the endpoint returns the
    # whole set as a bare JSON array with no wrapper key and no pagination.
    "folders": TallyEndpointConfig(
        name="folders",
        path="/workspaces/{workspaceId}/folders",
        data_selector="$",
        page_size_param=None,
        paginated=False,
        primary_keys=["workspaceId", "id"],
        partition_key="createdAt",
        fanout=_workspaces_fanout(),
    ),
    # One request per form. Returns a single aggregate object (visits, submissions, completion rate)
    # with no wrapper, no array, and no id of its own — one row per form, recomputed every sync.
    "form_analytics_metrics": TallyEndpointConfig(
        name="form_analytics_metrics",
        path="/forms/{formId}/analytics/metrics",
        data_selector="$",
        page_size_param=None,
        paginated=False,
        primary_keys=["formId"],
        # The aggregate carries no timestamp, so there is no stable field to partition it by.
        fanout=_forms_fanout(
            parent_params={"limit": FORMS_PAGE_SIZE},
            child_params={"period": FORM_ANALYTICS_PERIOD},
        ),
    ),
    # One request per form. Tally picks the bucket width for the period and returns it as
    # `interval`. The bucket key format is not documented, so it is kept as returned and not used
    # as a partition key.
    "form_analytics_visits": TallyEndpointConfig(
        name="form_analytics_visits",
        path="/forms/{formId}/analytics/visits",
        data_selector="$",
        page_size_param=None,
        paginated=False,
        primary_keys=["formId", "bucket"],
        fanout=_forms_fanout(
            parent_params={"limit": FORMS_PAGE_SIZE},
            child_params={"period": FORM_ANALYTICS_PERIOD},
        ),
        row_shape="time_series",
    ),
    "form_analytics_submissions": TallyEndpointConfig(
        name="form_analytics_submissions",
        path="/forms/{formId}/analytics/submissions",
        data_selector="$",
        page_size_param=None,
        paginated=False,
        primary_keys=["formId", "bucket"],
        fanout=_forms_fanout(
            parent_params={"limit": FORMS_PAGE_SIZE},
            child_params={"period": FORM_ANALYTICS_PERIOD},
        ),
        row_shape="time_series",
    ),
    "form_analytics_dimensions": TallyEndpointConfig(
        name="form_analytics_dimensions",
        path="/forms/{formId}/analytics/dimensions",
        data_selector="$",
        page_size_param=None,
        paginated=False,
        primary_keys=["formId", "dimension", "value"],
        fanout=_forms_fanout(
            parent_params={"limit": FORMS_PAGE_SIZE},
            child_params={"period": FORM_ANALYTICS_PERIOD},
        ),
        row_shape="dimensions",
    ),
    # One row per question block. The form-level `stats` repeat what form_analytics_metrics already
    # holds, so they are dropped. A form with no drop-off data returns a null body, which yields no rows.
    "form_analytics_drop_off": TallyEndpointConfig(
        name="form_analytics_drop_off",
        path="/forms/{formId}/analytics/drop-off",
        data_selector="$",
        page_size_param=None,
        paginated=False,
        primary_keys=["formId", "blockGroupUuid"],
        fanout=_forms_fanout(
            parent_params={"limit": FORMS_PAGE_SIZE},
            child_params={"period": FORM_ANALYTICS_PERIOD},
        ),
        row_shape="drop_off",
    ),
}

ENDPOINTS = tuple(TALLY_ENDPOINTS)

# Each of these sends one more request per form, and Tally allows 100 requests per minute per key,
# so they stay off until a user selects them.
OFF_BY_DEFAULT = (
    "form_analytics_visits",
    "form_analytics_submissions",
    "form_analytics_dimensions",
    "form_analytics_drop_off",
)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in TALLY_ENDPOINTS.items()
}
