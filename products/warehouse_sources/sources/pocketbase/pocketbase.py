import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import requests

from products.warehouse_sources.sources.pocketbase.settings import (
    COLLECTIONS_PAGE_SIZE,
    DATE_FIELD_TYPES,
    JSON_FIELD_TYPES,
    PAGE_SIZE,
    REQUEST_TIMEOUT,
    SYNCABLE_COLLECTION_TYPES,
    VALIDATION_TIMEOUT,
    PocketBaseCollection,
    PocketBaseField,
)
from products.warehouse_sources.sources.sdk import (
    UNRESOLVED_HOST_REASON,
    ResumableSourceManager,
    TemporaryHostResolutionError,
    frozen,
    is_url_allowed,
    make_tracked_session,
    parse_datetime_value,
    raise_for_retryable_status,
    raise_for_status_redacted,
    safe_url,
    validate_via_probe,
    vendor_retry,
)

# Prefixes of the messages raised below. `get_non_retryable_errors` matches on them.
TOKEN_REJECTED_ERROR = "PocketBase rejected the auth token"
NOT_SUPERUSER_ERROR = "PocketBase allows this request only for superusers"
NOT_FOUND_ERROR = "PocketBase answered 404"
BAD_REQUEST_ERROR = "PocketBase rejected the request"
REDIRECT_ERROR = "PocketBase answered with a redirect"
INCREMENTAL_FIELD_ERROR = "PocketBase can't sync this collection incrementally"
URL_NOT_ALLOWED_ERROR = "PocketBase can't connect to this URL"
RESPONSE_ERROR = "PocketBase did not answer with a list"

# The paths of the dashboard and of the API. Users paste either, and both live under the instance URL.
_URL_SUFFIXES = ("/_", "/api")
_MAX_COLLECTION_PAGES = 100


class PocketBaseConfigError(Exception):
    pass


class PocketBaseAuthError(Exception):
    pass


class PocketBaseRequestError(Exception):
    pass


@frozen
class PocketBaseResumeConfig:
    """Where the next page starts.

    `keys` are the fields the read sorts by: the incremental field first when there is one, then
    `id`. `last_values` are their values on the last record handed over.
    """

    keys: list[str]
    last_values: list[str] | None = None


def resolve_instance_url(raw_url: str) -> str:
    """Normalize the URL the user typed and check that PostHog may send the auth token there."""
    url = (raw_url or "").strip()
    if not url:
        raise PocketBaseConfigError("Enter the URL of your PocketBase instance.")
    if "://" not in url:
        url = f"https://{url}"
    parts = urlsplit(url)
    # The token rides in a header, so plain http would expose it on the network path.
    if parts.scheme != "https" or not parts.hostname:
        raise PocketBaseConfigError(
            "The PocketBase URL must be an https URL, for example https://pocketbase.example.com."
        )
    if parts.username or parts.password:
        raise PocketBaseConfigError("Remove the user name and password from the PocketBase URL.")
    if parts.query:
        raise PocketBaseConfigError("Remove the query string from the PocketBase URL.")
    path = parts.path.rstrip("/")
    for suffix in _URL_SUFFIXES:
        if path.endswith(suffix):
            path = path.removesuffix(suffix)
            break
    url = urlunsplit(("https", parts.netloc, path, "", ""))
    # The host is user input. Reject localhost, cloud metadata, internal domains and private IPs
    # before the token leaves the worker. This runs at validation and again on every sync.
    allowed, reason = is_url_allowed(url)
    if not allowed:
        if reason == UNRESOLVED_HOST_REASON:
            # A DNS blip, not a policy decision, so the sync retries it.
            raise TemporaryHostResolutionError(parts.hostname)
        raise PocketBaseConfigError(f"{URL_NOT_ALLOWED_ERROR}: {reason}")
    return url


def _error_detail(response: requests.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    message = str(payload.get("message") or "")[:200]
    data = payload.get("data")
    if isinstance(data, dict) and data:
        message = f"{message} {json.dumps(data)[:300]}"
    return message.strip()


def raise_for_pocketbase_status(response: requests.Response, url: str) -> None:
    status = response.status_code
    if status < 300:
        return
    if 300 <= status < 400:
        raise PocketBaseRequestError(f"{REDIRECT_ERROR} ({status}) from {safe_url(url)}")
    if status == 401:
        raise PocketBaseAuthError(f"{TOKEN_REJECTED_ERROR}: {_error_detail(response)}")
    if status == 403:
        raise PocketBaseAuthError(f"{NOT_SUPERUSER_ERROR}: {_error_detail(response)}")
    if status == 404:
        raise PocketBaseRequestError(f"{NOT_FOUND_ERROR} for {safe_url(url)}")
    if status == 400:
        raise PocketBaseRequestError(f"{BAD_REQUEST_ERROR}: {_error_detail(response)}")
    raise_for_status_redacted(response, url=url)


def _parse_collection(raw: dict[str, Any]) -> PocketBaseCollection:
    fields = tuple(
        PocketBaseField(
            name=str(field["name"]),
            type=str(field.get("type") or ""),
            hidden=bool(field.get("hidden")),
            required=bool(field.get("required")),
            on_create=bool(field.get("onCreate")),
            on_update=bool(field.get("onUpdate")),
        )
        for field in raw.get("fields") or []
        if isinstance(field, dict) and field.get("name")
    )
    return PocketBaseCollection(name=str(raw.get("name") or ""), type=str(raw.get("type") or ""), fields=fields)


def is_syncable(collection: PocketBaseCollection) -> bool:
    # System collections (`_superusers`, `_mfas`, `_otps`, `_externalAuths`, `_authOrigins`) hold
    # PocketBase's own auth state, not app data.
    return collection.type in SYNCABLE_COLLECTION_TYPES and not collection.name.startswith("_")


class PocketBaseClient:
    def __init__(self, instance_url: str, auth_token: str) -> None:
        self.base_url = resolve_instance_url(instance_url)
        self.token = (auth_token or "").strip()
        # Redirects stay off: the host was checked above, and a redirect could move the token elsewhere.
        self.session = make_tracked_session(
            headers={"Authorization": self.token, "Accept": "application/json"},
            redact_values=(self.token,),
            allow_redirects=False,
        )

    @vendor_retry()
    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        response = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
        raise_for_retryable_status(response, vendor="PocketBase", url=url)
        raise_for_pocketbase_status(response, url)
        try:
            payload = response.json()
        except ValueError as error:
            raise PocketBaseRequestError(f"{RESPONSE_ERROR}: {safe_url(url)} did not answer with JSON") from error
        if not isinstance(payload, dict):
            raise PocketBaseRequestError(f"{RESPONSE_ERROR}: {safe_url(url)} did not answer with a JSON object")
        return payload

    def validation_status(self) -> int | None:
        """One cheap request that only a superuser token can make. Returns the HTTP status, or None."""
        _ok, status = validate_via_probe(
            lambda: make_tracked_session(redact_values=(self.token,), allow_redirects=False),
            f"{self.base_url}/api/collections?perPage=1&skipTotal=1&fields=id",
            headers={"Authorization": self.token, "Accept": "application/json"},
            timeout=VALIDATION_TIMEOUT,
            allow_redirects=False,
        )
        return status

    def list_collections(self) -> list[PocketBaseCollection]:
        collections: list[PocketBaseCollection] = []
        for page in range(1, _MAX_COLLECTION_PAGES + 1):
            payload = self.get_json(
                "/api/collections",
                {"page": page, "perPage": COLLECTIONS_PAGE_SIZE, "skipTotal": 1, "sort": "name"},
            )
            items = payload.get("items")
            if not isinstance(items, list):
                raise PocketBaseRequestError(f"{RESPONSE_ERROR} of collections")
            collections.extend(_parse_collection(item) for item in items if isinstance(item, dict))
            if len(items) < _page_size(payload, COLLECTIONS_PAGE_SIZE):
                break
        return collections

    def get_collection(self, name: str) -> PocketBaseCollection:
        return _parse_collection(self.get_json(f"/api/collections/{quote(name, safe='')}"))


def _page_size(payload: dict[str, Any], requested: int) -> int:
    # The server lowers a `perPage` above its maximum and answers with the value it used.
    per_page = payload.get("perPage")
    if isinstance(per_page, int) and not isinstance(per_page, bool) and 0 < per_page <= requested:
        return per_page
    return requested


def quote_value(value: str) -> str:
    """A single-quoted filter literal. The filter parser reads `\\` and `\\'` as escapes."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def format_watermark(value: Any) -> str:
    """The watermark in PocketBase's date layout. Autodate values are text, so the filter compares strings."""
    parsed = parse_datetime_value(value)
    if parsed is None:
        raise ValueError(f"Cannot read {value!r} as a datetime")
    return f"{parsed:%Y-%m-%d %H:%M:%S}.{parsed.microsecond // 1000:03d}Z"


def _after(keys: list[str], values: list[str]) -> str:
    """Records that sort after `values` in the order of `keys`.

    For two keys, `k1 >= v1` comes first, so SQLite can use an index on `k1` for the OR.
    """
    if len(keys) == 1:
        return f"{keys[0]} > {quote_value(values[0])}"
    first, second = keys
    a, b = quote_value(values[0]), quote_value(values[1])
    return f"{first} >= {a} && ({first} > {a} || ({first} = {a} && {second} > {b}))"


def shape_row(record: dict[str, Any], date_fields: frozenset[str], json_fields: frozenset[str]) -> dict[str, Any]:
    row = dict(record)
    for name in date_fields:
        if name in row:
            # PocketBase sends an empty string for a date that was never set.
            value = row[name]
            row[name] = parse_datetime_value(value) if value else None
    for name in json_fields:
        # A JSON field can hold an object in one record and a number in the next, so the column is text.
        if row.get(name) is not None:
            row[name] = json.dumps(row[name])
    return row


def iter_records(
    client: PocketBaseClient,
    collection: PocketBaseCollection,
    incremental_field: str | None,
    watermark: Any,
    manager: ResumableSourceManager[PocketBaseResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    selectable = collection.selectable_fields
    names = [field.name for field in selectable]
    if "id" not in names:
        names.insert(0, "id")
    date_fields = frozenset(field.name for field in selectable if field.type in DATE_FIELD_TYPES)
    json_fields = frozenset(field.name for field in selectable if field.type in JSON_FIELD_TYPES)

    base_filters: list[str] = []
    if incremental_field is not None:
        if incremental_field not in collection.incremental_fields:
            raise PocketBaseConfigError(
                f"{INCREMENTAL_FIELD_ERROR} on {incremental_field}: it is not a visible autodate field"
            )
        keys = [incremental_field, "id"]
        # A record from before the field was added has an empty value. It can't hold a watermark,
        # so an incremental read leaves it out.
        base_filters.append(f"{incremental_field} != ''")
        if watermark is not None:
            # Inclusive: a record saved in the same millisecond as the watermark, after the last
            # read, would be lost otherwise. The merge on `id` drops the rows read twice.
            base_filters.append(f"{incremental_field} >= {quote_value(format_watermark(watermark))}")
    else:
        keys = ["id"]

    position = manager.load_state() if manager.can_resume() else None
    if position is None or position.keys != keys:
        position = PocketBaseResumeConfig(keys=keys)

    path = f"/api/collections/{quote(collection.name, safe='')}/records"
    while True:
        filters = list(base_filters)
        if position.last_values is not None:
            filters.append(_after(keys, position.last_values))
        params: dict[str, Any] = {
            "perPage": PAGE_SIZE,
            "skipTotal": 1,
            "sort": ",".join(keys),
            "fields": ",".join(names),
        }
        if filters:
            params["filter"] = " && ".join(f"({condition})" for condition in filters)

        payload = client.get_json(path, params)
        items = payload.get("items")
        if not isinstance(items, list):
            raise PocketBaseRequestError(f"{RESPONSE_ERROR} of records for {collection.name}")
        if not items:
            return

        last = items[-1]
        last_values = [str(last.get(key) or "") for key in keys]
        if last_values == position.last_values:
            raise PocketBaseRequestError(f"PocketBase returned the same page of {collection.name} twice")
        position = PocketBaseResumeConfig(keys=keys, last_values=last_values)
        # Staged before the yield it covers, so a hand-off resumes after this page.
        manager.save_state(position)
        yield [shape_row(item, date_fields, json_fields) for item in items if isinstance(item, dict)]

        if len(items) < _page_size(payload, PAGE_SIZE):
            return
