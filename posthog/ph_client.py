import os
import re
import atexit
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from numbers import Number
from typing import Any, cast
from uuid import UUID

from django.conf import settings

import structlog
import posthoganalytics
from posthoganalytics.contexts import get_tags

from posthog.clickhouse.query_tagging import get_query_tags
from posthog.cloud_utils import is_cloud, is_hobby
from posthog.utils import get_instance_region

PH_US_API_KEY = "sTMFPsFhdP1Ssg"
PH_US_HOST = "https://us.i.posthog.com"

PH_EU_API_KEY = "phc_dZ4GK1LRjhB97XozMSkEwPXx7OVANaJEwLErkY1phUF"
PH_EU_HOST = "https://eu.i.posthog.com"

# A `sync_mode` client sends, and retries, in the calling thread. One retry recovers a send whose
# connection dropped, and the short timeout keeps both tries under the SDK's default wait for one.
SYNC_SEND_MAX_RETRIES = 1
SYNC_SEND_TIMEOUT_SECONDS = 5

logger = structlog.get_logger(__name__)


def filter_scout_experiment_capture(message: dict[str, Any]) -> dict[str, Any] | None:
    if get_query_tags().is_scout_experiment is True:
        return None
    return message


def drop_exception_capture(message: dict[str, Any]) -> dict[str, Any] | None:
    if message.get("event") == "$exception":
        return None
    return message


def suppress_last_seen_updates(message: dict[str, Any]) -> dict[str, Any]:
    event = message.get("event", "")
    if event == "$exception" or event.startswith("$ai_") or get_tags().get("$update_person_last_seen_at") is False:
        message.setdefault("properties", {})["$update_person_last_seen_at"] = False
    return message


BeforeSend = Callable[[dict[str, Any]], dict[str, Any] | None]


def _query_without_sql_filters(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _query_without_sql_filters(item)
            for key, item in value.items()
            if not (value.get("kind") == "HogQLQuery" and key == "filters")
        }
    if isinstance(value, list):
        return [_query_without_sql_filters(item) for item in value]
    return value


def has_filtered_sql_query(value: Any) -> bool:
    if isinstance(value, dict):
        return (value.get("kind") == "HogQLQuery" and bool(value.get("filters"))) or any(
            has_filtered_sql_query(item) for item in value.values()
        )
    if isinstance(value, list):
        return any(has_filtered_sql_query(item) for item in value)
    return False


def filter_sql_query_capture(message: dict[str, Any]) -> dict[str, Any] | None:
    properties = message.get("properties", {})
    has_filtered_sql = has_filtered_sql_query(properties)
    # Exception chains and stack context can include expanded SQL beyond the query metadata.
    if message.get("event") == "$exception" and (has_filtered_sql or has_filtered_sql_query(get_query_tags().query)):
        return None
    if has_filtered_sql:
        properties = _query_without_sql_filters(properties)
    if properties.get("query_type") == "HogQLQuery":
        # ClickHouse errors can embed the compiled SQL with filter values substituted.
        properties = {key: value for key, value in properties.items() if key != "error_message"}
    return {**message, "properties": properties}


def self_hosted_capture_reaches_posthog() -> bool:
    return is_hobby() and not settings.TEST and not settings.SELF_CAPTURE


_URL_SEPARATOR = r"(?:/|%2F)"
_UUID = r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}"
_URL_VALUE = r"[^/?#&%\s\"'<>\\]+"
# The query of a reset link runs to its end in one greedy match, and a second pattern finds the token in it.
# Two passes keep the scan linear, whatever the length or number of the query parameters.
_RESET_QUERY = re.compile(
    rf"{_URL_SEPARATOR}(?:reset|reset_2fa){_URL_SEPARATOR}{_UUID}{_URL_SEPARATOR}?(?:\?|%3F)[^#\s\"'<>]*", re.IGNORECASE
)
# An export's render page and file links take the asset token in the query. The view decodes percent
# escapes in parameter names, so the whole query goes.
_EXPORTER_QUERY = re.compile(
    rf"({_URL_SEPARATOR}exporter(?:{_URL_SEPARATOR}(?:[^/?#%\s\"'<>]|%(?!2F|3F)[0-9a-f]{{2}})*)?)(?:\?|%3F)[^\s\"'<>]*",
    re.IGNORECASE,
)
_QUERY_TOKEN = re.compile(rf"((?:\?|&|%3F|%26)token(?:=|%3D)){_URL_VALUE}", re.IGNORECASE)
# The provisioning login views decode percent escapes in parameter names and values, so the whole query and
# fragment go. The frontend mirror keeps the same pattern for links that reach the app instead of the view.
_PROVISIONING_LOGIN_QUERY = re.compile(
    rf"({_URL_SEPARATOR}(?:agentic|api{_URL_SEPARATOR}+partners{_URL_SEPARATOR}+stripe){_URL_SEPARATOR}+login"
    rf"{_URL_SEPARATOR}*)(?:\?|%3F)[^\s<>]*",
    re.IGNORECASE,
)


def _redact_query_token(query: re.Match[str]) -> str:
    return _QUERY_TOKEN.sub(r"\1:token", query.group(0))


# Mirrors frontend/src/lib/utils/sensitiveUrlRedaction.ts. Password reset, two-factor reset and email
# verification links carry a token after the user id. The id of an invite link is itself the secret.
_SENSITIVE_URL_SEGMENTS: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    (
        re.compile(
            rf"({_URL_SEPARATOR}(?:reset|reset_2fa|verify_email){_URL_SEPARATOR}{_UUID}{_URL_SEPARATOR}){_URL_VALUE}",
            re.IGNORECASE,
        ),
        r"\1:token",
    ),
    (_RESET_QUERY, _redact_query_token),
    (_EXPORTER_QUERY, r"\1?:query"),
    (_PROVISIONING_LOGIN_QUERY, r"\1?:query"),
    (re.compile(rf"({_URL_SEPARATOR}signup{_URL_SEPARATOR}){_UUID}(?![0-9a-f])", re.IGNORECASE), r"\1:id"),
    # Invite signup passes the invite id to social login in the query.
    (re.compile(rf"((?:\?|&|%3F|%26)invite_id(?:=|%3D)){_UUID}(?![0-9a-f])", re.IGNORECASE), r"\1:id"),
)
_MAY_HOLD_SENSITIVE_URL = re.compile(r"reset|verify_email|signup|invite_id|login|exporter", re.IGNORECASE)


def _redact_sensitive_urls(value: Any) -> Any:
    """Returns the value itself when nothing in it changes, so an event without these URLs is not copied."""
    if isinstance(value, str):
        if not _MAY_HOLD_SENSITIVE_URL.search(value):
            return value
        redacted = value
        for pattern, replacement in _SENSITIVE_URL_SEGMENTS:
            redacted = pattern.sub(replacement, redacted)
        return value if redacted == value else redacted
    if isinstance(value, dict):
        redacted_dict = {key: _redact_sensitive_urls(item) for key, item in value.items()}
        return value if all(redacted_dict[key] is item for key, item in value.items()) else redacted_dict
    if isinstance(value, list):
        redacted_list = [_redact_sensitive_urls(item) for item in value]
        return value if all(new is old for new, old in zip(redacted_list, value)) else redacted_list
    return value


def redact_sensitive_url_segments(message: dict[str, Any]) -> dict[str, Any]:
    # The request context stamps the request URL on every event, and query tags carry the referer.
    properties = message.get("properties")
    redacted = _redact_sensitive_urls(properties)
    return message if redacted is properties else {**message, "properties": redacted}


def default_before_send(*, private_scout_capture: bool, self_hosted: bool) -> BeforeSend:
    # A self-hosted install captures to the PostHog US project by default. Its exceptions carry
    # that install's own stack traces and data, so they must not reach our error tracking.
    hooks: list[BeforeSend] = []
    if private_scout_capture:
        hooks.append(filter_scout_experiment_capture)
    if self_hosted:
        hooks.append(drop_exception_capture)
    hooks.append(filter_sql_query_capture)
    hooks.append(redact_sensitive_url_segments)
    hooks.append(suppress_last_seen_updates)

    def chained(message: dict[str, Any]) -> dict[str, Any] | None:
        for hook in hooks:
            next_message = hook(message)
            if next_message is None:
                return None
            message = next_message
        return message

    return chained


def _persisted_on_self_hosted(key: str) -> bool:
    # A self-hosted install has no flag service to evaluate against, so the operator turns flags on
    # with PERSISTED_FEATURE_FLAGS. The frontend already treats those keys as on, and the backend
    # must agree, or the UI calls endpoints that its flag check rejects.
    return key in settings.PERSISTED_FEATURE_FLAGS and not is_cloud()


def feature_enabled_or_false(
    key: str,
    distinct_id: Number | str | UUID | int,
    groups: Mapping[str, str | int] | None = None,
    person_properties: dict[str, Any] | None = None,
    group_properties: dict[str, dict[str, Any]] | None = None,
    only_evaluate_locally: bool = False,
    send_feature_flag_events: bool = True,
    disable_geoip: bool | None = None,
    device_id: str | None = None,
) -> bool:
    if _persisted_on_self_hosted(key):
        return True
    return (
        posthoganalytics.feature_enabled(
            key,
            distinct_id,
            groups=groups,
            person_properties=person_properties,
            group_properties=group_properties,
            only_evaluate_locally=only_evaluate_locally,
            send_feature_flag_events=send_feature_flag_events,
            disable_geoip=disable_geoip,
            device_id=device_id,
        )
        is True
    )


def get_feature_flag_or_none(
    key: str,
    distinct_id: str,
    groups: dict[str, str] | None = None,
    person_properties: dict[str, Any] | None = None,
    group_properties: dict[str, dict[str, Any]] | None = None,
    only_evaluate_locally: bool = False,
    send_feature_flag_events: bool = True,
) -> str | bool | None:
    """Variant-returning sibling of feature_enabled_or_false that never raises, so callers on
    paths that must not fail (cache writes, background tasks) can treat any failure as flag-off.

    Local evaluation cannot read stored person properties, so a flag with person-property
    conditions needs `person_properties` passed here, or those conditions fall through and the
    result diverges from what /flags gives the browser for the same person."""
    if _persisted_on_self_hosted(key):
        return True
    try:
        # The library annotates the return as Optional[FeatureFlag], but at runtime a plain
        # variant string or bool comes back, so cast like ee/hogai/utils/feature_flags.py does.
        return cast(
            "str | bool | None",
            posthoganalytics.get_feature_flag(
                key,
                distinct_id,
                groups=groups,
                person_properties=person_properties,
                group_properties=group_properties,
                only_evaluate_locally=only_evaluate_locally,
                send_feature_flag_events=send_feature_flag_events,
            ),
        )
    except Exception:
        logger.warning("get_feature_flag_failed", flag_key=key, exc_info=True)
        return None


def get_regional_ph_client(**kwargs: Any):
    if not is_cloud():
        return

    # send EU data to EU, US data to US
    region = get_instance_region()

    if not region:
        return

    return get_client(region, **kwargs)


class ScopedCapture:
    """The callable `ph_scoped_capture` yields: enqueues events, and exposes `flush()`.

    `__call__` only enqueues into the client's buffer; delivery happens on the background
    consumer and at context exit. Callers that checkpoint durable "events delivered" state
    (e.g. an idempotency stamp) must call `flush()` first, so that a crash after the
    checkpoint can't lose events still sitting in the buffer.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        if is_cloud() and self._client:
            self._client.capture(*args, **kwargs)

    def alias(self, previous_id: str, distinct_id: str) -> None:
        """Merge the person behind ``distinct_id`` into the person behind ``previous_id``.

        Ingestion refuses the merge when the ``distinct_id`` person is already identified.
        """
        if is_cloud() and self._client:
            self._client.alias(previous_id=previous_id, distinct_id=distinct_id)

    def flush(self) -> None:
        """Wait for every queued event to be attempted. Blocks; keep it off an event loop.

        `timeout_seconds=None` on purpose — the SDK's default is a 10 second budget, and on expiry
        it logs and returns with items still queued, giving a caller no way to tell a drained buffer
        from an abandoned one. A checkpoint written on that return is exactly the loss the flush is
        there to prevent. Unbounded turns that into a caller-visible stall instead, which is the
        better failure: nothing is checkpointed, so the work is simply retried.

        It is "attempted", not "delivered": the SDK's consumer acknowledges a batch on its way out
        whether or not the request succeeded, so a batch that exhausts its retries is dropped with
        only a log line. Delivery past that point is not something this call can promise.
        """
        if self._client:
            self._client.flush(timeout_seconds=None)


@contextmanager
def ph_scoped_capture(
    region: str = "US", *, raise_on_error: bool = False, event_region: str | None = None
) -> Iterator[ScopedCapture]:
    """Use this instead of posthoganalytics.capture() in Celery tasks — the global
    client's background flush may never run before the worker exits, silently losing events.
    This creates a dedicated client and flushes on context-manager exit.
    Pass the deployment region when events must stay in their regional project.
    Set event_region when the event's region differs from its destination.

    In a long-lived worker (e.g. Temporal activities), prefer `ph_background_capture` —
    the client setup and synchronous flush here add seconds of blocking per call.

    Usage::

        with ph_scoped_capture() as capture:
            capture(distinct_id="...", event="my_event", properties={...})
    """
    errors: list[Exception] = []

    def on_error(error: Exception, _batch: object) -> None:
        errors.append(error)

    ph_client = get_client(region, on_error=on_error) if raise_on_error else get_client(region)
    if ph_client and event_region is not None:
        ph_client.super_properties["region"] = event_region

    # Flush even when the caller's block raises — events already captured
    # before the exception shouldn't be dropped with the buffer.
    try:
        yield ScopedCapture(ph_client)
    finally:
        ph_client.shutdown()
    if errors:
        raise errors[0]


_background_clients: dict[str | None, Any] = {}
_background_client_lock = threading.Lock()


def ph_background_capture(event_region: str | None = None) -> ScopedCapture:
    """Capture through a process-lifetime client whose batches the SDK's consumer
    thread delivers in the background — no per-call client setup or blocking flush.

    For long-lived processes (e.g. Temporal workers) where `ph_scoped_capture`'s
    per-call dedicated client and synchronous flush would sit on the hot path.
    Delivery is best-effort: a bounded flush runs at interpreter exit, so don't use
    this where delivery must be confirmed before checkpointing durable state.
    """
    client = _background_clients.get(event_region)
    if client is None:
        with _background_client_lock:
            client = _background_clients.get(event_region)
            if client is None:
                client = get_client()
                if client and event_region is not None:
                    # The client's own `region` super property would otherwise overwrite the event's region.
                    client.super_properties["region"] = event_region
                # The SDK's own atexit hook only joins the consumer mid-batch without
                # draining the queue. atexit is LIFO, so this flush (registered after
                # the client's hook) runs first and drains what a graceful shutdown
                # enqueued last. Bounded (SDK default 10s) so a dead network can't
                # stall process exit.
                atexit.register(client.flush)
                _background_clients[event_region] = client
    return ScopedCapture(client)


def flush_background_capture() -> None:
    """Drain the process-lifetime clients, for a process that exits without running atexit hooks."""
    for client in list(_background_clients.values()):
        try:
            client.flush()
        except Exception:
            logger.warning("background_capture_flush_failed", exc_info=True)


def get_client(region: str = "US", **kwargs: Any):
    from posthoganalytics import Posthog

    api_key = None
    host = None
    if region == "EU":
        api_key = PH_EU_API_KEY
        host = PH_EU_HOST
    elif region == "US":
        api_key = PH_US_API_KEY
        host = PH_US_HOST
    else:
        return

    # A fresh client does not inherit the module-level `disabled` flag that apps.py sets
    # under TEST, so without this a test that runs in cloud mode captures to the real
    # project. Callers can still pass `disabled` explicitly to override.
    kwargs.setdefault("disabled", bool(settings.TEST or os.environ.get("OPT_OUT_CAPTURE", False)))
    before_send = kwargs.get("before_send")
    private_scout_capture = settings.SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE

    def capture_filter(message: dict[str, Any]) -> dict[str, Any] | None:
        if private_scout_capture and filter_scout_experiment_capture(message) is None:
            return None
        if before_send is not None:
            next_message = before_send(message)
            if next_message is None:
                return None
            message = next_message
        filtered_message = filter_sql_query_capture(message)
        if filtered_message is None:
            return None
        return suppress_last_seen_updates(redact_sensitive_url_segments(filtered_message))

    kwargs["before_send"] = capture_filter

    return Posthog(
        api_key,
        host=host,
        super_properties={"region": region},
        enable_full_ai_capture=True,
        **kwargs,
    )
