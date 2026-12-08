from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NotRequired, Optional, TypedDict

from requests import Session

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.sources.common.fanout_telemetry import FanoutParentSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http import RequestTimeout

from .auth import (
    APIKeyAuth,
    AuthConfigBase,
    BearerTokenAuth,
    HttpBasicAuth,
    OAuth2Auth,
    OAuth2ClientAuthMethod,
    OAuth2GrantType,
    TApiKeyLocation,
)
from .jsonpath_utils import TJsonPath, compile_path
from .paginators import (
    BasePaginator,
    HeaderLinkPaginator,
    JSONResponseCursorPaginator,
    JSONResponsePaginator,
    OffsetPaginator,
    PageNumberPaginator,
    SinglePagePaginator,
)

HTTPMethodBasic = Literal["get", "post", "put", "patch", "delete", "GET", "POST", "PUT", "PATCH", "DELETE"]
TSortOrder = Literal["asc", "desc"]
LastValueFunc = Callable[..., Any]
TTableHintTemplate = Any
TAnySchemaColumns = Any
TColumnNames = Any
TSchemaContract = Any
TTableFormat = Any
TWriteDispositionConfig = Any

PaginatorType = Literal[
    "json_response",
    "header_link",
    "auto",
    "single_page",
    "cursor",
    "offset",
    "page_number",
]


@frozen
class ParentRowFilter:
    """Bounds a warehouse parent scan to rows the parent API would still list.

    The API path's row set is shaped by the vendor's server-side list semantics (default
    windows, retention), which a full snapshot scan does not reproduce: an incremental
    parent table accumulates every row ever seen, so children fan out over parents the API
    stopped listing long ago. `field` is the parent's API field name; rows where it is NULL
    are kept, matching the per-row cutoff the Sentry tag-values iterator established.
    Omit the filter only for parents whose API genuinely returns the full collection.

    `not_older_than` is the vendor's list window, relative to scan time. `not_before` is an
    absolute floor a caller already computed, typically an incremental watermark, which lets
    a child skip parents it has processed before instead of reading and discarding them.
    Setting both floors the scan at whichever is tighter; at least one is required.
    """

    field: str
    not_older_than: timedelta | None = None
    not_before: datetime | None = None

    def __post_init__(self) -> None:
        if self.not_older_than is None and self.not_before is None:
            raise ValueError("ParentRowFilter needs not_older_than, not_before, or both")

    def floor(self, now: datetime) -> datetime:
        """The earliest value of `field` a row may carry and still be scanned."""
        floors = [] if self.not_older_than is None else [now - self.not_older_than]
        if self.not_before is not None:
            # A naive floor can't be compared against the timezone-aware scan time, and the
            # API timestamps this tracks are UTC.
            floors.append(self.not_before if self.not_before.tzinfo else self.not_before.replace(tzinfo=UTC))
        return max(floors)


class PaginatorTypeConfig(TypedDict, total=True):
    type: PaginatorType  # noqa


class PageNumberPaginatorConfig(PaginatorTypeConfig, total=False):
    initial_page: Optional[int]
    page_param: Optional[str]
    total_path: Optional[TJsonPath]
    maximum_page: Optional[int]
    param_location: Optional[str]  # "query" (default) or "json" (POST-body pagination)


class OffsetPaginatorConfig(PaginatorTypeConfig, total=False):
    limit: int
    offset: Optional[int]
    offset_param: Optional[str]
    limit_param: Optional[str]
    total_path: Optional[TJsonPath]
    total_header: Optional[str]
    maximum_offset: Optional[int]
    param_location: Optional[str]  # "query" (default) or "json" (POST-body pagination)


class HeaderLinkPaginatorConfig(PaginatorTypeConfig, total=False):
    links_next_key: Optional[str]


class JSONResponsePaginatorConfig(PaginatorTypeConfig, total=False):
    next_url_path: Optional[TJsonPath]


class JSONResponseCursorPaginatorConfig(PaginatorTypeConfig, total=False):
    cursor_path: Optional[TJsonPath]
    cursor_param: Optional[str]
    param_location: Optional[str]  # "query" (default) or "json" (POST-body pagination)
    raise_on_repeated_cursor: Optional[bool]


PaginatorConfig = (
    PaginatorType
    | PageNumberPaginatorConfig
    | OffsetPaginatorConfig
    | HeaderLinkPaginatorConfig
    | JSONResponsePaginatorConfig
    | JSONResponseCursorPaginatorConfig
    | BasePaginator
    | SinglePagePaginator
    | HeaderLinkPaginator
    | JSONResponsePaginator
    | JSONResponseCursorPaginator
    | OffsetPaginator
    | PageNumberPaginator
)


AuthType = Literal["bearer", "api_key", "http_basic", "oauth2"]


class AuthTypeConfig(TypedDict, total=True):
    type: AuthType  # noqa


class BearerTokenAuthConfig(TypedDict, total=False):
    type: Optional[AuthType]  # noqa
    token: str


class ApiKeyAuthConfig(AuthTypeConfig, total=False):
    name: Optional[str]
    api_key: str
    location: Optional[TApiKeyLocation]


class HttpBasicAuthConfig(AuthTypeConfig, total=True):
    username: str
    password: str


class OAuth2AuthConfig(AuthTypeConfig, total=False):
    # Mirrors OAuth2Auth.__init__. Every field is optional so the engine's generic
    # create_auth(auth_class(**exclude_keys(config, {"type"}))) unpacking works; the
    # non-secret fields live in the manifest, the secrets are injected at sync time.
    token_url: str
    client_id: str
    client_secret: str
    grant_type: Optional[OAuth2GrantType]
    scopes: Optional[str]
    refresh_token: str
    access_token: str
    access_token_name: Optional[str]
    expires_in_name: Optional[str]
    expiry_date_format: Optional[str]
    extra_token_request_params: Optional[dict[str, str]]
    token_request_headers: Optional[dict[str, str]]
    client_auth_method: Optional[OAuth2ClientAuthMethod]
    manages_own_token: Optional[
        bool
    ]  # False from integration injection: token is minted+persisted up front, so the engine must never mint


AuthConfig = (
    AuthConfigBase
    | AuthType
    | BearerTokenAuthConfig
    | ApiKeyAuthConfig
    | HttpBasicAuthConfig
    | OAuth2AuthConfig
    | BearerTokenAuth
    | APIKeyAuth
    | HttpBasicAuth
    | OAuth2Auth
)


class ClientConfig(TypedDict, total=False):
    base_url: str
    headers: Optional[dict[str, str]]
    auth: Optional[AuthConfig]
    paginator: Optional[PaginatorConfig]
    # Optional pre-built session. Sources that need SSRF-guarding or other custom
    # transport behaviour pass one here; left unset, RESTClient builds a tracked session.
    session: Optional[Session]
    # Cap on retry attempts per request. Left unset, RESTClient uses its default;
    # the inline preview sets 1 so a rate-limited endpoint errors instead of sleeping.
    max_retries: int
    # Ceiling (seconds) on the exponential backoff between retries when the response carries no
    # server-provided delay. Left unset, RESTClient uses its default. Raise it for an endpoint whose
    # rate-limit window is longer than the default ceiling, so the retry budget can outlast the window.
    retry_backoff_max_seconds: float
    # Longest time one request may take with all of its tries and waits, and longest server-provided delay
    # (`Retry-After` or a rate limit reset header) the client waits for. Left unset, the
    # `DATA_WAREHOUSE_SOURCE_*` settings apply. Raise both for a vendor with a longer rate limit window.
    retry_budget_seconds: float
    retry_after_max_seconds: float
    # SSRF host-pinning. When set (even to an empty list), every outgoing request URL —
    # including paginator next-page links and seeded resume URLs — must resolve to one of
    # these hosts; the base_url host is always implicitly allowed. Off-host URLs are rejected
    # so a spoofed ``next`` link can't exfiltrate credentials. Pair with allow_redirects=False.
    # A host entry is reached over the base URL's scheme and port; an origin entry
    # (``https://host:port``) allows exactly that scheme and port.
    allowed_hosts: Optional[list[str]]
    # When False, redirects are not followed and any 3xx is rejected — closes the redirect-based
    # off-host escape that host-pinning alone would miss. Defaults to True (follow redirects).
    allow_redirects: bool
    # When True, redirects are followed one hop at a time, and a hop whose target fails the
    # ``allowed_hosts`` check is refused before it is sent. Overrides ``allow_redirects``.
    follow_redirects_within_allowed_hosts: bool
    # Regex the host of a vendor's presigned storage must fully match. With redirects disabled, a
    # 302/303 to an HTTPS host matching it is fetched with a bare GET that carries no credentials,
    # and its body (gunzipped when needed, capped in size) is read as the page.
    presigned_redirect_host_pattern: Optional[str]
    # Per-request (connect, read) timeout in seconds. Left unset, the tracked session applies
    # `default_request_timeout()`. A source pointed at a customer-controlled host should set a
    # tighter value. A single float applies to both connect and read; a tuple sets them separately.
    request_timeout: Optional[RequestTimeout]
    # When False, this client's default tracked session is built with HTTP sample capture
    # disabled — for endpoints whose bodies carry sensitive PII the name-based sample scrubbers
    # aren't guaranteed to catch (e.g. student/HR records). Requests are still metered and
    # logged. Left unset, capture follows the operator-configured sample rules as normal. No
    # effect when a pre-built `session` is supplied instead.
    capture: bool


class IncrementalArgs(TypedDict, total=False):
    cursor_path: str
    initial_value: Optional[str]
    last_value_func: Optional[LastValueFunc]
    end_value: Optional[str]
    row_order: Optional[TSortOrder]
    convert: Optional[Callable[..., Any]]


class IncrementalConfig(IncrementalArgs, total=False):
    start_param: str
    end_param: Optional[str]
    param_location: Optional[str]  # "query" (default) or "json" (POST-body cursor)


ParamBindType = Literal["resolve", "incremental"]


class ParamBindConfig(TypedDict):
    type: ParamBindType  # noqa


class ResolveParamConfig(ParamBindConfig):
    resource: str
    field: str


class IncrementalParamConfig(ParamBindConfig, IncrementalArgs):
    pass


@dataclass
class ResolvedParam:
    param_name: str
    resolve_config: ResolveParamConfig
    field_path: TJsonPath = field(init=False)

    def __post_init__(self) -> None:
        self.field_path = compile_path(self.resolve_config["field"])


class ResponseAction(TypedDict, total=False):
    status_code: Optional[int | str]
    content: Optional[str]
    # Match on a value inside the parsed JSON body rather than on raw text. ``json_field`` is a
    # dotted path from the body root (e.g. ``"code"``, ``"error.type"``) and the action matches when
    # the value there is one of ``json_values``. For an API that answers HTTP 200 and carries the
    # outcome in the body: substring matching on the serialized body would depend on the API's
    # whitespace and on the value not appearing elsewhere in the payload.
    json_field: Optional[str]
    json_values: Optional[list[Any]]
    # One of:
    #  - "ignore" — treat the matched response as a valid empty page and stop pagination.
    #  - "retry"  — raise a retryable error so the request is re-issued (for an HTTP-200 body-level
    #               error envelope, e.g. a rate-limit signal carried in the JSON, or to promote a
    #               non-5xx status like 408 to retryable). The framework retries on HTTP status only,
    #               so this is the hook for content-classified retries.
    #  - "raise"  — raise a permanent (non-retryable) error with ``message``, for a success-status
    #               body error envelope that should fail loud with an actionable message that
    #               ``get_non_retryable_errors`` can match.
    action: str
    # Message for the "raise" action (and, optionally, "retry"). Authored in the manifest, so it
    # carries no secret — kept out of any URL. Falls back to a status-only default when unset.
    message: Optional[str]


class Endpoint(TypedDict, total=False):
    path: Optional[str]
    method: Optional[HTTPMethodBasic]
    params: Optional[dict[str, ResolveParamConfig | IncrementalParamConfig | Any]]
    json: Optional[dict[str, Any]]
    paginator: Optional[PaginatorConfig]
    data_selector: Optional[TJsonPath]
    # When True, a response whose ``data_selector`` matches nothing (the key is absent) raises
    # instead of yielding an empty page — fail-loud on an unexpected/changed API response shape,
    # rather than silently syncing 0 rows. A present-but-empty list is still a valid 0-row page.
    data_selector_required: Optional[bool]
    # Relaxes ``data_selector_required`` for empty-container bodies: when True, a 200 whose body is an
    # empty ``{}`` or ``[]`` is treated as a valid 0-row page instead of a shape mismatch. For sources
    # whose API drops the envelope key entirely for an empty collection. A body carrying other keys is
    # still a shape change and still fails loud. No effect unless ``data_selector_required`` is set.
    data_selector_empty_ok: Optional[bool]
    # When True, a 200 whose parsed body isn't the expected list shape (selector matches nothing, or
    # the matched value / selector-less body isn't a list) raises a RETRYABLE error and the request is
    # reissued — for sources that defensively treat an unexpected 200-body shape as transient. This is
    # the retryable counterpart of ``data_selector_required`` (which fails loud permanently); set at
    # most one of the two.
    data_selector_malformed_retryable: Optional[bool]
    response_actions: Optional[list[ResponseAction]]
    incremental: Optional[IncrementalConfig]


class ResourceBase(TypedDict, total=False):
    table_name: Optional[TTableHintTemplate]
    max_table_nesting: Optional[int]
    write_disposition: Optional[TTableHintTemplate]
    parent: Optional[TTableHintTemplate]
    columns: Optional[TTableHintTemplate]
    primary_key: Optional[TTableHintTemplate]
    merge_key: Optional[TTableHintTemplate]
    schema_contract: Optional[TTableHintTemplate]
    table_format: Optional[TTableHintTemplate]
    selected: Optional[bool]
    parallelized: Optional[bool]


class EndpointResourceBase(ResourceBase, total=False):
    endpoint: Optional[str | Endpoint]
    include_from_parent: Optional[list[str]]
    # Per-item transform applied after ``data_selector`` and before type coercion, for reshaping
    # a row the selector can't express (e.g. flattening JSON:API ``attributes`` into the row root).
    # Wired through to ``Resource.add_map``; must be dict -> dict (1:1).
    data_map: Optional[Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]]
    # When set, the resource's pages come from this callable instead of HTTP pagination —
    # ``endpoint`` is kept only for dependency-graph bookkeeping. Used to drive a fan-out
    # child from an already-synced warehouse parent table.
    data_iterator: Optional[Callable[[], Iterator[list[dict[str, Any]]]]]
    # Which source served this resource's rows, for fan-out telemetry. Set by
    # ``build_dependent_resource`` only after the warehouse table resolves, so it names the parent
    # the run actually read rather than the one its config asked for.
    parent_source: Optional[FanoutParentSource]
    # Set on a resumable fan-out child to save where the parent listing stands, so a resume starts
    # there instead of paging the parent from the start. Only for sources that store the fan-out
    # state they receive unchanged: the state gains a `parent` key and keeps two pages of `completed`.
    # Ignored when the source passes `on_parent_error`.
    resume_parent_pagination: Optional[bool]


class EndpointResource(EndpointResourceBase, total=False):
    name: TTableHintTemplate


class RESTAPIConfig(TypedDict):
    client: ClientConfig
    resource_defaults: NotRequired[Optional[EndpointResourceBase]]
    resources: list[str | EndpointResource]
