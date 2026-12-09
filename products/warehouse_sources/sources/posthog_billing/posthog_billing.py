import json
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from products.warehouse_sources.sources.posthog_billing.settings import (
    FORECAST_ITEM_FIELDS,
    INVOICE_FIELDS,
    POSTHOG_BILLING_ENDPOINTS,
    REGION_HOSTS,
    TIER_FORECAST_FIELDS,
    PosthogBillingEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    coerce_date,
    frozen,
    make_tracked_session,
    raise_for_retryable_status,
    raise_for_status_redacted,
    reach_safe_point,
    validate_via_probe,
    vendor_retry,
)

REQUEST_TIMEOUT_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 20.0

HISTORY_START = date(2020, 1, 1)
# Billing serves at most a year per series request. Shorter windows keep each query well inside
# its timeout for organizations with many projects.
WINDOW_DAYS = 180
SERIES_PAGE_SIZE = 500
INVOICE_PAGE_SIZE = 100
MAX_PAGES_PER_WALK = 1000
SERIES_BREAKDOWNS = json.dumps(["type", "team"])

INVALID_ORGANIZATION_ID = "The organization ID must be a UUID. Copy it from Settings, Organization, General in PostHog."
FULL_BILLING_TABLES_OFF = (
    'The invoices and forecast tables need "Sync invoices and forecast" turned on. Turn it on in the source '
    "settings and enter the personal API key again, or turn those tables off."
)
BROAD_KEY = (
    "This key can do more than read billing. Create a personal API key with only the `billing:read` scope and "
    "use that one."
)


class PosthogBillingResponseError(Exception):
    pass


class PosthogBillingFullAccessTablesOffError(Exception):
    pass


@frozen
class PosthogBillingResumeConfig:
    # The timeseries window to read next (yyyy-mm-dd), and the page cursor within it or within the invoices.
    window_start: str | None = None
    cursor: str | None = None
    window_end: str | None = None
    complete: bool = False


def normalize_organization_id(organization_id: str) -> str:
    return str(uuid.UUID(organization_id.strip()))


def billing_base_url(region: str, organization_id: str) -> str:
    return f"{REGION_HOSTS[region]}/api/organizations/{normalize_organization_id(organization_id)}/billing/"


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}


def make_session(api_key: str) -> requests.Session:
    session = make_tracked_session(redact_values=(api_key,), allow_redirects=False, capture=False)
    session.headers.update(_headers(api_key))
    return session


@vendor_retry(attempts=3, backoff_max=30.0, safe_point=reach_safe_point)
def _fetch(session: requests.Session, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    response = session.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
    raise_for_retryable_status(response, vendor="PostHog", url=url)
    raise_for_status_redacted(response, url=url)
    return response.json()


def next_cursor(next_url: Any, seen: set[str]) -> str | None:
    # The `next` link carries the host the API saw, so only its cursor is read.
    if not isinstance(next_url, str) or not next_url:
        return None
    values = parse_qs(urlparse(next_url).query).get("cursor")
    cursor = values[0] if values else None
    if cursor is None:
        return None
    if cursor in seen:
        raise PosthogBillingResponseError("PostHog billing returned a next page that repeats an earlier page")
    if len(seen) >= MAX_PAGES_PER_WALK:
        raise PosthogBillingResponseError(f"PostHog billing returned more than {MAX_PAGES_PER_WALK} pages")
    seen.add(cursor)
    return cursor


def timeseries_rows(
    results: Any, config: PosthogBillingEndpointConfig, keep_zeros: bool = False
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for series in results or []:
        breakdown = series.get("breakdown_value")
        if not isinstance(breakdown, list) or len(breakdown) != 2:
            # A row without its project would merge into the wrong key, so a changed shape stops the sync.
            raise PosthogBillingResponseError(
                f"PostHog billing returned a {config.name} series without a usage type and project breakdown"
            )
        usage_type, project = breakdown
        try:
            project_id = int(project)
        except (TypeError, ValueError):
            raise PosthogBillingResponseError(
                f"PostHog billing returned a {config.name} series for a project with no numeric ID"
            ) from None
        label = series.get("label") or ""
        _project, separator, product_label = label.partition("::")
        for day, value in zip(series.get("dates") or [], series.get("data") or [], strict=False):
            # Most products are idle on most days in most projects, so a first load leaves zeros out. An
            # incremental run keeps them: the merge only replaces keys it receives, and a day billing
            # corrects to zero would otherwise keep its old amount.
            if not value and not keep_zeros:
                continue
            rows.append(
                {
                    "date": date.fromisoformat(day),
                    "usage_type": usage_type,
                    "project_id": project_id,
                    "product": product_label if separator else label,
                    config.value_column: value,
                }
            )
    return rows


def forecast_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    period = data.get("billing_period") or {}
    shared = {
        "billing_period_start": period.get("current_period_start"),
        "billing_period_end": period.get("current_period_end"),
        "computed_at": data.get("computed_at"),
        "total_projected_amount_usd": data.get("projected_total_amount_usd"),
        "total_projected_amount_usd_with_limit": data.get("projected_total_amount_usd_with_limit"),
        "total_projected_amount_usd_after_discount": data.get("projected_total_amount_usd_after_discount"),
        "total_projected_amount_usd_with_limit_after_discount": data.get(
            "projected_total_amount_usd_with_limit_after_discount"
        ),
    }
    rows: list[dict[str, Any]] = []
    for product in data.get("products") or []:
        rows.append({**_forecast_item(product), "parent_key": None, **shared})
        for addon in product.get("addons") or []:
            rows.append({**_forecast_item(addon), "parent_key": product.get("key"), **shared})
    return rows


def _forecast_item(item: dict[str, Any]) -> dict[str, Any]:
    row = _pick(item, FORECAST_ITEM_FIELDS)
    tiers = row["tier_forecast"]
    if isinstance(tiers, list):
        row["tier_forecast"] = [_pick(tier, TIER_FORECAST_FIELDS) for tier in tiers if isinstance(tier, dict)]
    return row


def invoice_rows(results: Any) -> list[dict[str, Any]]:
    return [_pick(invoice, INVOICE_FIELDS) for invoice in results or []]


def _pick(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: item.get(field) for field in fields}


@frozen
class DateWindow:
    start: date
    end: date


def windows_from(start: date, end: date) -> Iterator[DateWindow]:
    while start <= end:
        window_end = min(start + timedelta(days=WINDOW_DAYS - 1), end)
        yield DateWindow(start=start, end=window_end)
        start = window_end + timedelta(days=1)


def _resumed_windows(
    start: date, end: date, resume: PosthogBillingResumeConfig | None
) -> tuple[Iterable[DateWindow], str | None]:
    if resume is None or not resume.window_start:
        return windows_from(start, end), None
    start = date.fromisoformat(resume.window_start)
    if not (resume.cursor and resume.window_end):
        return windows_from(start, end), resume.cursor
    first = DateWindow(start=start, end=date.fromisoformat(resume.window_end))
    return [first, *windows_from(first.end + timedelta(days=1), end)], resume.cursor


def _load_resume(manager: ResumableSourceManager[PosthogBillingResumeConfig]) -> PosthogBillingResumeConfig | None:
    return manager.load_state() if manager.can_resume() else None


def _timeseries_items(
    session: requests.Session,
    url: str,
    config: PosthogBillingEndpointConfig,
    start: date,
    end: date,
    manager: ResumableSourceManager[PosthogBillingResumeConfig],
    keep_zeros: bool = False,
    team_ids: list[int] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    resume = _load_resume(manager)
    if resume is not None and resume.complete:
        return
    windows, cursor = _resumed_windows(start, end, resume)
    for window in windows:
        window_start, window_end = window.start, window.end
        seen = {cursor} if cursor else set()
        while True:
            params: dict[str, Any] = {
                "interval": "day",
                "breakdowns": SERIES_BREAKDOWNS,
                "start_date": window_start.isoformat(),
                "end_date": window_end.isoformat(),
                "limit": SERIES_PAGE_SIZE,
            }
            if team_ids is not None:
                params["team_ids"] = json.dumps(team_ids)
            if cursor:
                params["cursor"] = cursor
            data = _fetch(session, url, params)
            rows = timeseries_rows(data.get("results"), config, keep_zeros)
            cursor = next_cursor(data.get("next"), seen)

            if cursor:
                manager.save_state(
                    PosthogBillingResumeConfig(
                        window_start=window_start.isoformat(), window_end=window_end.isoformat(), cursor=cursor
                    )
                )
            elif window_end < end:
                next_start = window_end + timedelta(days=1)
                manager.save_state(PosthogBillingResumeConfig(window_start=next_start.isoformat()))
            else:
                manager.save_state(PosthogBillingResumeConfig(complete=True))

            if rows:
                yield rows
            else:
                manager.safe_point()

            if not cursor:
                break


def _invoice_items(
    session: requests.Session,
    url: str,
    manager: ResumableSourceManager[PosthogBillingResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    resume = _load_resume(manager)
    if resume is not None and resume.complete:
        return
    cursor = resume.cursor if resume is not None else None
    seen = {cursor} if cursor else set()
    while True:
        params: dict[str, Any] = {"limit": INVOICE_PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        data = _fetch(session, url, params)
        rows = invoice_rows(data.get("results"))
        cursor = next_cursor(data.get("next"), seen)
        manager.save_state(PosthogBillingResumeConfig(cursor=cursor, complete=cursor is None))

        if rows:
            yield rows
        else:
            manager.safe_point()

        if not cursor:
            return


def _today() -> date:
    return datetime.now(UTC).date()


def series_start(should_use_incremental_field: bool, db_incremental_field_last_value: Any) -> date:
    if should_use_incremental_field and db_incremental_field_last_value is not None:
        start = coerce_date(db_incremental_field_last_value)
        if start is None:
            raise ValueError(f"Cannot read the incremental cursor {db_incremental_field_last_value!r} as a date")
        return max(start, HISTORY_START)
    return HISTORY_START


def posthog_billing_source(
    region: str,
    api_key: str,
    organization_id: str,
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[PosthogBillingResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    team_ids: list[int] | None = None,
    full_billing_tables: bool = False,
) -> SourceResponse:
    config = POSTHOG_BILLING_ENDPOINTS[endpoint]
    if config.needs_full_access and not full_billing_tables:
        raise PosthogBillingFullAccessTablesOffError(FULL_BILLING_TABLES_OFF)
    url = f"{billing_base_url(region, organization_id)}{config.path}"

    def items() -> Iterator[list[dict[str, Any]]]:
        session = make_session(api_key)
        if config.kind == "timeseries":
            start = series_start(should_use_incremental_field, db_incremental_field_last_value)
            keep_zeros = should_use_incremental_field and db_incremental_field_last_value is not None
            yield from _timeseries_items(
                session, url, config, start, _today(), resumable_source_manager, keep_zeros, team_ids
            )
        elif config.kind == "invoices":
            yield from _invoice_items(session, url, resumable_source_manager)
        elif config.kind == "forecast":
            yield forecast_rows(_fetch(session, url))
        else:
            projects = _fetch(session, url).get("results") or []
            yield [project for project in projects if team_ids is None or project.get("id") in team_ids]

    return SourceResponse(
        name=endpoint,
        items=items,
        primary_keys=config.primary_keys,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def validate_credentials(region: str, api_key: str, organization_id: str) -> tuple[bool, str | None]:
    try:
        base_url = billing_base_url(region, organization_id)
    except ValueError:
        return False, INVALID_ORGANIZATION_ID

    # The project list needs the same access as the usage and spend tables, and costs billing little.
    _ok, status = validate_via_probe(
        lambda: make_session(api_key),
        f"{base_url}projects/",
        allow_redirects=False,
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    if status == 200:
        return _check_key_scopes(region, api_key)
    if status == 401:
        return False, "PostHog didn't accept this personal API key. It may be revoked. Create a new key and try again."
    if status == 403:
        return (
            False,
            "This key can't read billing for this organization. Give the key the `billing:read` scope and access "
            "to this organization, and check that your user can see billing usage and spend.",
        )
    if status == 404:
        return False, "PostHog found no organization with this ID in this region. Check the ID and the region."
    if status is None:
        return False, "Couldn't reach PostHog. Try again in a few minutes."
    return False, f"PostHog returned an unexpected status code ({status}). Try again in a few minutes."


def _check_key_scopes(region: str, api_key: str) -> tuple[bool, str | None]:
    # The stored key is the user's whole API credential, so one that can do more than read billing is refused.
    try:
        response = make_session(api_key).get(
            f"{REGION_HOSTS[region]}/api/personal_api_keys/@current/",
            timeout=PROBE_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        scopes = response.json().get("scopes") if response.status_code == 200 else None
    except (requests.RequestException, ValueError, AttributeError):
        scopes = None
    if not isinstance(scopes, list):
        return False, "Couldn't check the scopes of this key. Try again in a few minutes."
    if set(scopes) != {"billing:read"}:
        return False, BROAD_KEY
    return True, None


def endpoint_permissions(
    region: str, api_key: str, organization_id: str, endpoints: list[str], full_billing_tables: bool = False
) -> dict[str, str | None]:
    permissions: dict[str, str | None] = dict.fromkeys(endpoints)
    gated = [
        name
        for name in endpoints
        if name in POSTHOG_BILLING_ENDPOINTS and POSTHOG_BILLING_ENDPOINTS[name].needs_full_access
    ]
    if not gated:
        return permissions
    if not full_billing_tables:
        return {**permissions, **dict.fromkeys(gated, FULL_BILLING_TABLES_OFF)}

    try:
        base_url = billing_base_url(region, organization_id)
    except ValueError:
        return permissions

    # Invoices and the forecast need the same access, so one probe answers for both.
    _ok, status = validate_via_probe(
        lambda: make_session(api_key),
        f"{base_url}invoices/?limit=1",
        allow_redirects=False,
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    if status == 200:
        return permissions
    if status == 403:
        message = (
            "This table needs full billing access, which organization owners have, and admins unless billing "
            "is limited to owners. Use a key of a user with that access."
        )
    else:
        message = "Couldn't check this key's access to invoices and the forecast. Try again in a few minutes."
    return {**permissions, **dict.fromkeys(gated, message)}
