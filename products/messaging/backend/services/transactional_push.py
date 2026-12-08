"""Transactional push notifications: a push template made sendable over the API. Each one is backed by a workflow
that runs once per send, so sends get the workflow's metrics, run history and versions."""

import json
import time
import threading
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any
from uuid import UUID, uuid5

import requests
import structlog

from posthog.models.team import Team
from posthog.plugins.plugin_server_api import (
    TransactionalPushDeadlineExceeded,
    send_transactional_push as run_transactional_push_workflow,
)
from posthog.redis import get_client

from products.messaging.backend.facade.contracts import (
    BatchTooLarge,
    ContentTooLarge,
    DeliveryUnavailable,
    EmailNotQueued,
    IdempotencyKeyInFlight,
    IdempotencyKeyReused,
    InvalidIdempotencyKey,
    InvalidRequest,
    PushBatchRecipient,
    PushBusy,
    QueuedEmail,
    QuotaLimited,
    TemplateNotSendable,
    TemplateNotTransactional,
    TransactionalEmailError,
    TransactionalPushPaused,
)
from products.messaging.backend.services.transactional_email import (
    BATCH_SHARED_MAX_BYTES,
    IDEMPOTENCY_KEY_PATTERN,
    TransactionalPushTemplate,
    check_sendable,
    encoded_size,
    push_content,
    queued_send,
    raise_refusal,
    refusal_code_of,
)
from products.messaging.backend.services.transactional_email_status import _KEYED_RUN_ID_NAMESPACE
from products.workflows.backend.facade.api import WorkflowNotFound, get_workflow_summary
from products.workflows.backend.facade.transactional_push import transactional_push_workflow_matches

logger = structlog.get_logger(__name__)

TRANSACTIONAL_PUSH_RUN_SCOPE = "transactional-push"
PUSH_BATCH_PARALLEL_REQUESTS = 10
# A recipient not reached by then is answered as unconfirmed, so a stalled CDP service can't hold the request.
PUSH_BATCH_TIMEOUT_SECONDS = 30
# The CDP service only checks the request and queues it, so a single send that takes longer means it's stalling.
PUSH_SEND_TIMEOUT_SECONDS = 5
# A web process that serves requests from a thread pool waits on the CDP service in at most this many of them.
PUSH_REQUESTS_PER_PROCESS = 3
# A worker that serves one request at a time is held by a push for its whole wait. After this many failed requests in
# PUSH_PAUSE_SECONDS, every web process refuses pushes at once for the rest of that time, so pushes to a stalled CDP
# service can't take the workers that email sends need. A batch counts once, and a call cut short by its own batch's
# time limit doesn't count, so neither one slow batch nor a few refused connections during a CDP deploy pause it. A call
# that runs out its own time does count, because that is how a stalled CDP service looks.
PUSH_FAILURES_BEFORE_PAUSE = 20
PUSH_PAUSE_SECONDS = 30
PUSH_FAILURES_KEY = "transactional_push:cdp_failures"
# Refused before calling the CDP service. The encrypted run around the data has to fit its 1.5 MiB queue message.
PUSH_MESSAGE_DATA_MAX_BYTES = 1024 * 1024
# The same as BATCH_COPIED_BYTES_MAX, which the CDP service applies to an email batch.
PUSH_BATCH_COPIED_MAX_BYTES = 16 * 1024 * 1024
# These hold for every recipient, so a batch refused for all of them answers once instead of per recipient.
WHOLE_BATCH_REFUSALS = (QuotaLimited, TransactionalPushPaused, DeliveryUnavailable)

_push_requests = threading.BoundedSemaphore(PUSH_REQUESTS_PER_PROCESS)


def _cdp_paused() -> bool:
    try:
        return int(get_client().get(PUSH_FAILURES_KEY) or 0) >= PUSH_FAILURES_BEFORE_PAUSE
    except Exception:
        logger.exception("transactional_push_pause_check_failed")
        return False


_COUNT_FAILURE_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


def _count_cdp_failure() -> None:
    try:
        # One script, so a counter that expires between two calls can't come back without an expiry and pause pushes
        # for good.
        get_client().eval(_COUNT_FAILURE_SCRIPT, 1, PUSH_FAILURES_KEY, PUSH_PAUSE_SECONDS)
    except Exception:
        logger.exception("transactional_push_failure_count_failed")


@contextmanager
def _push_request() -> Iterator[None]:
    # Refuses instead of waiting, because a waiting request holds its thread too. Taken before the pause check, so a
    # slow Redis holds at most this many threads.
    if not _push_requests.acquire(blocking=False):
        raise PushBusy()
    try:
        if _cdp_paused():
            raise DeliveryUnavailable()
        yield
    finally:
        _push_requests.release()


PUSH_REFUSALS: dict[str, tuple[type[TransactionalEmailError], str]] = {
    "quota_limited": (QuotaLimited, "The project is over its quota for push notifications."),
    "idempotency_key_in_flight": (
        IdempotencyKeyInFlight,
        "A request with this idempotency key is still being processed. Retry in a few seconds.",
    ),
    "idempotency_key_reused": (
        IdempotencyKeyReused,
        "This idempotency key was already used for a different notification. Use a new key for a new notification.",
    ),
    "not_sendable": (
        TransactionalPushPaused,
        "This push notification's workflow isn't active or no longer only sends a push. Turn it back on, or "
        "save the template again to restore it.",
    ),
    "invalid_request": (
        InvalidRequest,
        "The push pipeline couldn't accept a field of this notification, so it wasn't sent. Check the distinct "
        "ID and message data, then send it again.",
    ),
}


def send_transactional_push(
    team: Team,
    template: TransactionalPushTemplate,
    *,
    distinct_id: str,
    message_data: dict[str, Any],
    idempotency_key: str | None = None,
) -> QueuedEmail:
    """Queue one push notification from a transactional push template to every device of one person."""
    if idempotency_key is not None and not IDEMPOTENCY_KEY_PATTERN.fullmatch(idempotency_key):
        raise InvalidIdempotencyKey(
            "The Idempotency-Key header must be 1 to 255 visible ASCII characters, with no spaces."
        )
    hog_flow_id = _transactional_push_workflow_id(team.id, template, keyed=idempotency_key is not None)
    with _push_request():
        return _queue_push(
            team.id,
            hog_flow_id,
            distinct_id=distinct_id,
            message_data=message_data,
            idempotency_key=idempotency_key,
            deadline=time.monotonic() + PUSH_SEND_TIMEOUT_SECONDS,
            expected_channels=_push_channels(template),
        )


def transactional_push_run_id(team_id: int, hog_flow_id: UUID, idempotency_key: str) -> UUID:
    """The ID the CDP service gives a keyed push, so a batch recipient that failed is named like one that was queued.

    Mirrors transactionalPushRunId in the CDP service, which builds the name with JSON.stringify and so leaves
    non-ASCII characters unescaped.
    """
    name = json.dumps(
        [team_id, f"{TRANSACTIONAL_PUSH_RUN_SCOPE}:{hog_flow_id}", idempotency_key],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return uuid5(_KEYED_RUN_ID_NAMESPACE, name)


def check_push_batch(message_data: dict[str, Any], recipients_data: Sequence[dict[str, Any]]) -> None:
    """Refuse a batch whose shared data, or all its copies of data together, are over the email batch's caps."""
    if encoded_size(message_data) > BATCH_SHARED_MAX_BYTES:
        raise ContentTooLarge(
            f"The `message_data` that a batch sends to every recipient can be at most "
            f"{BATCH_SHARED_MAX_BYTES // 1024} KiB. Send larger notifications one at a time."
        )
    copied = len(recipients_data) * _pipeline_size(message_data) + sum(map(_pipeline_size, recipients_data))
    if copied > PUSH_BATCH_COPIED_MAX_BYTES:
        raise BatchTooLarge()


def _pipeline_size(value: dict[str, Any]) -> int:
    """The bytes of the value as the CDP service would write it, which is how an email batch is measured."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(errors="backslashreplace"))


def send_transactional_push_batch(
    team: Team,
    template: TransactionalPushTemplate,
    recipients: Sequence[PushBatchRecipient],
    *,
    shared_message_data: dict[str, Any] | None = None,
) -> tuple[QueuedEmail | EmailNotQueued, ...]:
    """Queue one push notification per recipient, in the order of `recipients`. A recipient the push pipeline refuses
    fails only its own result, unless every recipient was refused for the same reason that holds for the whole batch."""
    hog_flow_id = _transactional_push_workflow_id(team.id, template, keyed=True)
    channels = _push_channels(template)
    deadline = time.monotonic() + PUSH_BATCH_TIMEOUT_SECONDS
    failures: list[Exception] = []

    def queue(recipient: PushBatchRecipient) -> QueuedEmail | EmailNotQueued:
        try:
            now = time.monotonic()
            if now >= deadline:
                raise DeliveryUnavailable()
            send_deadline = now + PUSH_SEND_TIMEOUT_SECONDS
            return _queue_push(
                team.id,
                hog_flow_id,
                distinct_id=recipient.distinct_id,
                message_data={**(shared_message_data or {}), **recipient.message_data},
                idempotency_key=recipient.idempotency_key,
                deadline=min(deadline, send_deadline),
                batch_failures=failures,
                cut_by_batch=deadline < send_deadline,
                expected_channels=channels,
            )
        except (TransactionalEmailError, DeliveryUnavailable) as e:
            message_id = transactional_push_run_id(team.id, hog_flow_id, recipient.idempotency_key)
            return EmailNotQueued(message_id=str(message_id), error=e)

    with _push_request(), ThreadPoolExecutor(max_workers=min(PUSH_BATCH_PARALLEL_REQUESTS, len(recipients))) as pool:
        results = tuple(pool.map(queue, recipients))
    if failures:
        _count_cdp_failure()
    errors = [result.error for result in results if isinstance(result, EmailNotQueued)]
    if len(errors) == len(results) and isinstance(errors[0], WHOLE_BATCH_REFUSALS):
        if all(type(error) is type(errors[0]) for error in errors):
            raise errors[0]
    return results


def _queue_push(
    team_id: int,
    hog_flow_id: UUID,
    *,
    distinct_id: str,
    message_data: dict[str, Any],
    idempotency_key: str | None,
    deadline: float,
    batch_failures: list[Exception] | None = None,
    cut_by_batch: bool = False,
    expected_channels: list[Any] | None = None,
) -> QueuedEmail:
    if _pipeline_size(message_data) > PUSH_MESSAGE_DATA_MAX_BYTES:
        raise ContentTooLarge(
            f"A push notification's `message_data` can be at most {PUSH_MESSAGE_DATA_MAX_BYTES // (1024 * 1024)} MiB. "
            "Make it smaller."
        )
    payload: dict[str, Any] = {"distinct_id": distinct_id, "variables": message_data}
    if idempotency_key is not None:
        # The CDP service holds the key, because only it knows whether the push was queued.
        payload["idempotency_key"] = idempotency_key
    if expected_channels is not None:
        # The channels the sender saw, so the CDP service refuses a workflow that was changed to send elsewhere.
        payload["expected_channels"] = expected_channels
    try:
        response = run_transactional_push_workflow(team_id, str(hog_flow_id), payload, deadline=deadline)
    except UnicodeEncodeError:
        # A lone surrogate in the data can't be sent as UTF-8, so a retry fails the same way.
        raise InvalidRequest("`message_data` holds text that isn't valid Unicode.") from None
    except Exception as e:
        logger.exception("transactional_push_queue_failed", team_id=team_id, hog_flow_id=str(hog_flow_id))
        if isinstance(e, requests.RequestException) and not (
            isinstance(e, TransactionalPushDeadlineExceeded) and cut_by_batch
        ):
            if batch_failures is None:
                _count_cdp_failure()
            else:
                batch_failures.append(e)
        raise DeliveryUnavailable() from e
    if response.status_code == 413:
        raise ContentTooLarge("The push notification is larger than PostHog can send. Make its message data smaller.")
    if response.status_code != 202:
        refusal_code = refusal_code_of(response)
        refusal = PUSH_REFUSALS.get(refusal_code or "")
        raise_refusal(
            refusal,
            log_event="transactional_push_queue_rejected",
            team_id=team_id,
            hog_flow_id=hog_flow_id,
            status_code=response.status_code,
            refusal_code=refusal_code,
        )
    try:
        return queued_send(response)
    except KeyError as e:
        # Accepted, but the answer names no run, so whether the push goes out isn't known.
        logger.exception("transactional_push_answer_unreadable", team_id=team_id, hog_flow_id=str(hog_flow_id))
        raise DeliveryUnavailable() from e


def _push_channels(template: TransactionalPushTemplate) -> list[Any]:
    push = (template.content or {}).get("push")
    return list(push.get("channels") or []) if isinstance(push, dict) else []


def _transactional_push_workflow_id(team_id: int, template: TransactionalPushTemplate, *, keyed: bool) -> UUID:
    if template.type != "push":
        raise TemplateNotSendable("The template isn't a push template. Send it with the email API instead.")
    if not template.transactional_hog_flow_id:
        raise TemplateNotTransactional("The template isn't transactional. Make it transactional to send it.")
    # A category's type can change after the template was made transactional.
    check_sendable(
        team_id,
        template_type=template.type,
        content=template.content,
        message_category_id=template.message_category_id,
    )
    try:
        workflow = get_workflow_summary(team_id=team_id, workflow_id=str(template.transactional_hog_flow_id))
    except WorkflowNotFound as e:
        raise TransactionalPushPaused("This push notification's workflow no longer exists.") from e
    # A keyed send may be the retry of one queued before the workflow was turned off. The CDP service answers it with
    # that first result, and refuses a new send to a workflow that isn't active.
    if workflow.status != "active" and not keyed:
        raise TransactionalPushPaused("This push notification's workflow isn't active. Turn it back on to send.")
    # The template's review covers only what the template writes into its workflow, so a push step edited in the
    # workflow itself could send content nobody reviewed.
    if not transactional_push_workflow_matches(
        team_id=team_id, hog_flow_id=template.transactional_hog_flow_id, content=push_content(template)
    ):
        raise TransactionalPushPaused(
            "This push notification's workflow was changed outside its template, so it wasn't sent. Save the "
            "template again to restore it."
        )
    return template.transactional_hog_flow_id
