import io
import re
import hmac
import json
import uuid
import socket
import hashlib
import threading
import http.client
from datetime import timedelta
from time import monotonic
from typing import Any, Literal, Optional, Union
from urllib.parse import urlsplit

from django.conf import settings

import requests
import structlog
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict

from posthog.jwt import PosthogJwtAudience
from posthog.models.utils import UUIDT
from posthog.redis import get_client
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose
from posthog.security.oob_domains import matched_oob_domain
from posthog.security.outbound_proxy import internal_requests_session
from posthog.settings import CDP_API_URL, INTERNAL_API_SECRET, PLUGINS_RELOAD_REDIS_URL

logger = structlog.get_logger(__name__)


_READS = frozenset({"GET", "HEAD", "OPTIONS"})


class _PooledReadsFreshWrites(HTTPAdapter):
    def __init__(self) -> None:
        super().__init__()
        self._connection_per_call = HTTPAdapter(pool_connections=0)

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        if request.method in _READS:
            return super().send(request, *args, **kwargs)
        return self._connection_per_call.send(request, *args, **kwargs)


def _session_that_pools_reads_and_opens_a_connection_per_write() -> requests.Session:
    session = internal_requests_session()
    adapter = _PooledReadsFreshWrites()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


internal_requests = _session_that_pools_reads_and_opens_a_connection_per_write()

# NOTE: Any message publishing to the workers should be done here so that it is easy to find and update if needed


def get_internal_api_headers() -> dict[str, str]:
    return {"x-internal-api-secret": INTERNAL_API_SECRET} if INTERNAL_API_SECRET else {}


def publish_message(channel: str, payload: Union[dict, str]):
    message = json.dumps(payload) if not isinstance(payload, str) else payload
    get_client(PLUGINS_RELOAD_REDIS_URL).publish(channel, message)


def reload_plugins_on_workers():
    logger.info("Reloading plugins on workers")
    publish_message("reload-plugins", "")


def reload_action_on_workers(team_id: int, action_id: int):
    logger.info(f"Reloading action {action_id} on workers")
    publish_message("reload-action", {"teamId": team_id, "actionId": action_id})


def drop_action_on_workers(team_id: int, action_id: int):
    logger.info(f"Dropping action {action_id} on workers")
    publish_message("drop-action", {"teamId": team_id, "actionId": action_id})


def reload_hog_functions_on_workers(team_id: int, hog_function_ids: list[str]):
    logger.info(f"Reloading hog functions {hog_function_ids} on workers")
    publish_message("reload-hog-functions", {"teamId": team_id, "hogFunctionIds": hog_function_ids})


def reload_hog_flows_on_workers(team_id: int, hog_flow_ids: list[str]):
    logger.info(f"Reloading hog flows {hog_flow_ids} on workers")
    publish_message("reload-hog-flows", {"teamId": team_id, "hogFlowIds": hog_flow_ids})


def reload_evaluations_on_workers(team_id: int, evaluation_ids: list[str]):
    logger.info(f"Reloading evaluations {evaluation_ids} on workers")
    publish_message("reload-evaluations", {"teamId": team_id, "evaluationIds": evaluation_ids})


def reload_provider_keys_on_workers(team_id: int, provider_key_ids: list[str]):
    logger.info(f"Reloading provider keys {provider_key_ids} on workers")
    publish_message("reload-provider-keys", {"teamId": team_id, "providerKeyIds": provider_key_ids})


def reload_all_hog_functions_on_workers():
    logger.info(f"Reloading all hog functions on workers")
    publish_message("reload-all-hog-functions", {})


def reload_integrations_on_workers(team_id: int, integration_ids: list[int]):
    logger.info(f"Reloading integrations {integration_ids} on workers")
    publish_message("reload-integrations", {"teamId": team_id, "integrationIds": integration_ids})


def reload_team_workflows_config_on_workers(team_id: int):
    logger.info(f"Reloading team workflows config for team {team_id} on workers")
    publish_message("reload-team-workflows-config", {"teamId": team_id})


def populate_plugin_capabilities_on_workers(plugin_id: str):
    logger.info(f"Populating plugin capabilities for plugin {plugin_id} on workers")
    publish_message("populate-plugin-capabilities", {"pluginId": plugin_id})


def create_hog_invocation_test(team_id: int, hog_function_id: str, payload: dict) -> requests.Response:
    logger.info(f"Creating hog invocation test for hog function {hog_function_id} on workers")
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_functions/{hog_function_id}/invocations",
        json=payload,
        headers=get_internal_api_headers(),
    )


def create_hog_flow_invocation_test(team_id: int, hog_flow_id: str, payload: dict) -> requests.Response:
    logger.info(f"Creating hog flow invocation test for hog flow {hog_flow_id} on workers")
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/invocations",
        json=payload,
        headers=get_internal_api_headers(),
    )


# The web tier mints this token as it mints the cancel tokens, so it shares their key on its own audience.
WORKFLOWS_MANUAL_RUN_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_MANUAL_RUN,
    settings_name="WORKFLOWS_CANCEL_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def create_hog_flow_manual_invocation(
    team_id: int, hog_flow_id: str, user_id: str, variables: dict[str, object]
) -> requests.Response:
    """Run a manually triggered workflow for `user_id`, the email of the user who started it.
    The caller checks that the user may edit the workflow. Raises RuntimeError when the signing
    key is not set. CdpApi.postHogFlowManualInvocation verifies the token."""
    logger.info(f"Creating manual hog flow invocation for hog flow {hog_flow_id} on workers")
    token = WORKFLOWS_MANUAL_RUN_JWT_PURPOSE.mint({"team_id": team_id, "hog_flow_id": hog_flow_id, "user_id": user_id})
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/manual_invocations",
        json={"user_id": user_id, "variables": variables},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )


def create_hog_flow_scheduled_invocation(
    team_id: int, hog_flow_id: str, variables: dict[str, object]
) -> requests.Response:
    logger.info(f"Creating scheduled hog flow invocation for hog flow {hog_flow_id} on workers")
    # Same rationale as get_hog_flow_in_flight_count below: a stalled CDP connection must not pin
    # the calling request thread indefinitely.
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/scheduled_invocations",
        json={"variables": variables},
        headers=get_internal_api_headers(),
        timeout=10,
    )


WORKFLOWS_SCHEDULED_RUNS_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_SCHEDULED_RUNS,
    settings_name="WORKFLOWS_CANCEL_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def create_hog_flow_scheduled_invocations(runs: list[dict[str, Any]]) -> requests.Response:
    token = WORKFLOWS_SCHEDULED_RUNS_JWT_PURPOSE.mint({"team_ids": sorted({run["team_id"] for run in runs})})
    return internal_requests.post(
        CDP_API_URL + "/api/hog_flows/scheduled_invocations",
        json={"runs": runs},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )


def get_hog_flow_in_flight_count(team_id: int, hog_flow_id: str) -> requests.Response:
    # The count scans every in-flight row for the flow, which can be slow on a very large flow with
    # a cold visibility map. The timeout keeps a slow scan from pinning the calling request thread —
    # callers already treat any failure as "count unavailable" and render the impact without it.
    return internal_requests.get(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/in_flight_count",
        headers=get_internal_api_headers(),
        timeout=10,
    )


WORKFLOWS_RESCHEDULE_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_RESCHEDULE_PARKED,
    settings_name="WORKFLOWS_RESCHEDULE_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def _mint_reschedule_parked_jwt(team_id: int, hog_flow_id: str) -> str:
    """Short-lived scoped JWT for one reschedule_parked call — a leaked token can only sweep this
    one team + workflow. Signed with the dedicated key (never INTERNAL_API_SECRET / SECRET_KEY /
    JWT_SIGNING_KEY, per .agents/security.md); raises when unprovisioned so the sweep fails closed.
    Verified in the plugin server's CdpApi.postHogFlowRescheduleParked."""
    if not WORKFLOWS_RESCHEDULE_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_RESCHEDULE_JWT_SECRET is not configured — cannot call reschedule_parked")
    return WORKFLOWS_RESCHEDULE_JWT_PURPOSE.mint({"team_id": team_id, "hog_flow_id": hog_flow_id})


def reschedule_hog_flow_parked_jobs(
    team_id: int,
    hog_flow_id: str,
    action_ids: list[str],
    sweep_floor: Optional[str] = None,
    sweep_until: Optional[str] = None,
) -> requests.Response:
    """One slice of the timing-edit reschedule sweep. Callers loop, threading the returned
    sweep_floor/sweep_until into follow-up slices, until the response says done. The timeout keeps
    a hung plugin server from pinning the calling Celery worker; the caller's retry/backoff owns
    recovery. Sized above the endpoint's worst-case slice (chunk sleeps + chunked UPDATEs)."""
    payload: dict = {"action_ids": action_ids}
    if sweep_floor and sweep_until:
        payload["sweep_floor"] = sweep_floor
        payload["sweep_until"] = sweep_until
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/reschedule_parked",
        json=payload,
        headers={"Authorization": f"Bearer {_mint_reschedule_parked_jwt(team_id, hog_flow_id)}"},
        timeout=30,
    )


# Dedicated cancel key, distinct from reschedule_parked's: the scoped-JWT rule is one key per
# caller/callee surface, and cancel mints from the web tier while reschedule mints from the
# worker, so a leak of one tier's key can't forge the other's calls. The distinct audience
# still keeps a cancel-invocations token useless for cancel-batch (and vice versa).
WORKFLOWS_CANCEL_INVOCATIONS_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_CANCEL_INVOCATIONS,
    settings_name="WORKFLOWS_CANCEL_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def _mint_cancel_invocations_jwt(team_id: int, hog_flow_id: str) -> str:
    """Short-lived scoped JWT for one invocations/cancel call — a leaked token can only cancel runs
    of this one team + workflow. Raises when unprovisioned so the call fails closed. Verified in
    the plugin server's CdpApi.postHogFlowCancelInvocations."""
    if not WORKFLOWS_CANCEL_INVOCATIONS_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_CANCEL_JWT_SECRET is not configured — cannot cancel invocations")
    return WORKFLOWS_CANCEL_INVOCATIONS_JWT_PURPOSE.mint({"team_id": team_id, "hog_flow_id": hog_flow_id})


# Same dedicated cancel key as cancel-invocations (both mint from the web tier), on its own audience.
WORKFLOWS_CANCEL_BATCH_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_CANCEL_BATCH,
    settings_name="WORKFLOWS_CANCEL_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def _mint_cancel_batch_jwt(team_id: int, hog_flow_id: str, batch_job_id: str) -> str:
    """Short-lived scoped JWT for one batch_jobs/:id/cancel call — a leaked token can only stop
    this one batch run of this one team + workflow. Raises when unprovisioned so the call fails
    closed. Verified in the plugin server's CdpApi.postHogFlowCancelBatchJob."""
    if not WORKFLOWS_CANCEL_BATCH_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_CANCEL_JWT_SECRET is not configured — cannot stop the batch run")
    return WORKFLOWS_CANCEL_BATCH_JWT_PURPOSE.mint(
        {"team_id": team_id, "hog_flow_id": hog_flow_id, "batch_job_id": batch_job_id}
    )


def cancel_hog_flow_batch_job(team_id: int, hog_flow_id: str, batch_job_id: str) -> requests.Response:
    """Flag a batch run's resolver job and all its child runs for cancellation — they share
    parent_run_id, so the CDP side sweeps both with one selector. Bounded like the invocation
    cancel: `done: false` means another call is needed for the rest. The timeout covers the
    endpoint's worst-case chunked sweep (chunk sleeps + UPDATEs)."""
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/batch_jobs/{batch_job_id}/cancel",
        json={},
        headers={"Authorization": f"Bearer {_mint_cancel_batch_jwt(team_id, hog_flow_id, batch_job_id)}"},
        timeout=30,
    )


WORKFLOWS_STEP_RESUME_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_STEP_RESUME,
    settings_name="WORKFLOWS_STEP_RESUME_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def _mint_step_resume_jwt(team_id: int, origin_key: str) -> str:
    """Short-lived scoped JWT for one step_resume call, pinned to the team and the dispatch key so a
    leaked token can wake exactly one step. Verified in the plugin server's CdpApi.postWorkflowStepResume."""
    if not WORKFLOWS_STEP_RESUME_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_STEP_RESUME_JWT_SECRET is not configured — cannot call step_resume")
    return WORKFLOWS_STEP_RESUME_JWT_PURPOSE.mint({"team_id": team_id, "origin_key": origin_key})


def resume_workflow_step(team_id: int, origin_key: str, status: str, result: dict) -> requests.Response:
    """Wake the parked workflow step that dispatched `origin_key`. 409 means the worker still holds the
    job and the caller should retry. A 200 carries the outcome in its body."""
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/workflow_steps/resume",
        json={"origin_key": origin_key, "status": status, "result": result},
        headers={"Authorization": f"Bearer {_mint_step_resume_jwt(team_id, origin_key)}"},
        timeout=10,
    )


CDP_LIQUID_VALIDATE_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.CDP_LIQUID_VALIDATE,
    settings_name="CDP_LIQUID_VALIDATE_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


LIQUID_VALIDATE_MAX_RESPONSE_BYTES = 256 * 1024


class LiquidValidationDeadlineExceeded(Exception):
    pass


class LiquidValidationResponseTooLarge(Exception):
    pass


def _set_response_socket_timeout(response: requests.Response, seconds: float) -> None:
    raw = getattr(response, "raw", None)
    fp = getattr(getattr(raw, "_fp", None), "fp", None)
    sock = getattr(getattr(fp, "raw", None), "_sock", None)
    if sock is None:
        sock = getattr(getattr(raw, "_connection", None), "sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(max(seconds, 0.001))


def _iter_response_chunks(response: requests.Response) -> Any:
    raw_fp = getattr(getattr(response, "raw", None), "_fp", None)
    content_encoding = (response.headers.get("Content-Encoding") or "").lower()
    if raw_fp is not None and hasattr(raw_fp, "read1") and (not content_encoding or content_encoding == "identity"):
        while True:
            chunk = raw_fp.read1(8192)
            if not chunk:
                if not getattr(raw_fp, "chunked", False):
                    remaining_bytes = getattr(raw_fp, "length", None)
                    if isinstance(remaining_bytes, int) and remaining_bytes > 0:
                        raise requests.exceptions.ChunkedEncodingError(
                            f"Liquid validation response truncated with {remaining_bytes} bytes remaining"
                        )
                break
            yield chunk
        return
    yield from response.iter_content(chunk_size=8192)


def validate_liquid_templates(
    team_id: int,
    values: dict[str, Any],
    *,
    timeout: float | tuple[float, float] = 2,
    deadline: float | None = None,
) -> requests.Response:
    """Parse the Liquid in each value with the plugin server's LiquidJS, which renders it at send time.
    A 200 maps each input key with a broken template to its error. Raises when the key is unset."""
    read_timeout = timeout[1] if isinstance(timeout, tuple) else timeout
    response = internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/liquid/validate",
        json={"values": values},
        headers={
            "Authorization": f"Bearer {CDP_LIQUID_VALIDATE_JWT_PURPOSE.mint({'team_id': team_id})}",
            "Accept-Encoding": "identity",
        },
        timeout=timeout,
        stream=True,
        allow_redirects=False,
    )
    if getattr(response, "_content", None) is False:
        if response.status_code != 200:
            response.close()
            return response
        chunks: list[bytes] = []
        total = 0
        try:
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise LiquidValidationDeadlineExceeded("Liquid validation response exceeded deadline")
                _set_response_socket_timeout(response, min(read_timeout, remaining))
            try:
                for chunk in _iter_response_chunks(response):
                    total += len(chunk)
                    if total > LIQUID_VALIDATE_MAX_RESPONSE_BYTES:
                        raise LiquidValidationResponseTooLarge("Liquid validation response exceeded byte limit")
                    chunks.append(chunk)
                    if deadline is not None:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise LiquidValidationDeadlineExceeded("Liquid validation response exceeded deadline")
                        _set_response_socket_timeout(response, min(read_timeout, remaining))
            except (requests.RequestException, TimeoutError, OSError, http.client.HTTPException) as e:
                if deadline is not None and monotonic() >= deadline:
                    raise LiquidValidationDeadlineExceeded("Liquid validation response exceeded deadline") from e
                if isinstance(e, requests.RequestException):
                    raise
                if isinstance(e, TimeoutError):
                    raise requests.ReadTimeout(str(e)) from e
                raise requests.ConnectionError(str(e)) from e
            response._content = b"".join(chunks)
        finally:
            response.close()
    return response


WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_EMAIL,
    settings_name="WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


# The workers that wake parked steps also wake parked batch resolvers, so the two share a key. The
# audience keeps a token for one from waking the other.
WORKFLOWS_RESUME_BATCH_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_RESUME_BATCH,
    settings_name="WORKFLOWS_STEP_RESUME_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


def _mint_transactional_email_jwt(team_id: int, **route_claims: str) -> str:
    """Short-lived scoped JWT for one transactional email request, pinned to the team and to its route's claims,
    such as the transactional email's workflow, so a leaked token can only make that request. Verified in the
    plugin server's CdpApi."""
    if not WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET is not configured — cannot send email")
    return WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE.mint({"team_id": team_id, **route_claims})


def send_transactional_email(
    team_id: int, hog_flow_id: str, payload: dict, *, timeout: float = 10
) -> requests.Response:
    """Run a transactional email's workflow once. `payload` carries the recipient, the recipient's distinct_id and
    the template variables. 202 means queued, 429 means the team is over its email quota."""
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/transactional_email",
        json=payload,
        headers={"Authorization": f"Bearer {_mint_transactional_email_jwt(team_id, hog_flow_id=hog_flow_id)}"},
        timeout=timeout,
    )


WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_PUSH,
    settings_name="WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRETS",
    default_ttl=timedelta(minutes=2),
)


# Mirrors TokenMacPurpose in nodejs/src/cdp/services/hogflows/transactional-push.ts.
TransactionalPushMacPurpose = Literal["body", "person"]


def transactional_push_mac(signing_key: str, purpose: TransactionalPushMacPurpose, value: bytes) -> str:
    """Keyed, because anyone holding a token reads its claims and could guess a short login code or a distinct ID
    from a plain hash. The key is derived from the push signing key, so it signs nothing else and rotates with it."""
    purpose_key = hmac.new(
        signing_key.encode(), f"posthog:workflows:send_transactional_push:{purpose}".encode(), hashlib.sha256
    ).digest()
    return hmac.new(purpose_key, value, hashlib.sha256).hexdigest()


def _mint_transactional_push_jwt(team_id: int, hog_flow_id: str, distinct_id: str, body: bytes) -> str:
    """A token for one push request to one person. The CDP service accepts each `jti` once, so a retry needs a new
    token."""
    if not WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRET is not configured, cannot send push")
    signing_key = WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.signing_keys()[0]
    return WORKFLOWS_TRANSACTIONAL_PUSH_JWT_PURPOSE.mint(
        {
            "team_id": team_id,
            "hog_flow_id": hog_flow_id,
            # A hash, because a long non-ASCII distinct ID makes the token too large for the CDP service's headers.
            "person_mac": transactional_push_mac(signing_key, "person", distinct_id.encode()),
            # So whoever holds the token can't send another message with it.
            "body_mac": transactional_push_mac(signing_key, "body", body),
            "jti": uuid.uuid4().hex,
        }
    )


class TransactionalPushDeadlineExceeded(requests.Timeout):
    pass


TRANSACTIONAL_PUSH_CONNECT_TIMEOUT_SECONDS = 2
TRANSACTIONAL_PUSH_MAX_RESPONSE_BYTES = 64 * 1024


def send_transactional_push(team_id: int, hog_flow_id: str, payload: dict, *, deadline: float) -> requests.Response:
    """Run a transactional push's workflow once. `payload` carries the recipient's distinct_id and the template
    variables. 202 means queued, 429 means the team is over its quota. Gives up at `deadline`, a `monotonic()` time,
    even while the CDP service is still sending its answer."""
    if not settings.CDP_TRANSACTIONAL_PUSH_API_URL:
        raise RuntimeError("CDP_TRANSACTIONAL_PUSH_API_URL is not configured, cannot send push")
    # Compact, so the bytes sent match the size Django checked. The token signs these exact bytes.
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    token = _mint_transactional_push_jwt(team_id, hog_flow_id, payload["distinct_id"], body)
    return _post_within_deadline(
        settings.CDP_TRANSACTIONAL_PUSH_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/transactional_push",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept-Encoding": "identity"},
        deadline=deadline,
    )


class _ReadsUntilDeadline(io.RawIOBase):
    """Socket reads that each wait at most until the deadline, so an answer that trickles in still ends there."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        # A socket file keeps the socket open after http.client closes the connection under a finished response.
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        left = self._deadline - monotonic()
        if left <= 0:
            raise TimeoutError("The push request ran past its deadline")
        self._sock.settimeout(left)
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


def _response_reading_until(deadline: float) -> Any:
    class _ResponseReadingUntilDeadline(http.client.HTTPResponse):
        def __init__(self, sock: socket.socket, *args: Any, **kwargs: Any) -> None:
            super().__init__(sock, *args, **kwargs)
            self.fp = io.BufferedReader(_ReadsUntilDeadline(sock, deadline))

    return _ResponseReadingUntilDeadline


# A lookup that outlives its request keeps its thread, so a stalled resolver can hold at most this many per process.
TRANSACTIONAL_PUSH_MAX_DNS_LOOKUPS = 8
_push_dns_lookups = threading.BoundedSemaphore(TRANSACTIONAL_PUSH_MAX_DNS_LOOKUPS)


class TransactionalPushLookupsBusy(Exception):
    """Every address lookup slot of this process is taken. Says nothing about the push service, so it must not count
    toward the pause that every process shares."""


def _resolve_within(host: str, port: int, deadline: float) -> tuple[Any, ...]:
    """The address of `host`, or DeadlineExceeded at `deadline`. A DNS lookup ignores socket timeouts, so it runs on a
    thread of its own that a stalled resolver can keep instead of the request."""
    if matched_oob_domain(host):
        raise requests.ConnectionError("The push service's host is on a domain PostHog doesn't connect to")
    slots = _push_dns_lookups
    if not slots.acquire(blocking=False):
        raise TransactionalPushLookupsBusy("Earlier lookups of the push service's address are still running")
    found: list[Any] = []

    def resolve() -> None:
        try:
            found.append(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0])
        except OSError as e:
            found.append(e)
        finally:
            slots.release()

    lookup = threading.Thread(target=resolve, daemon=True)
    lookup.start()
    lookup.join(max(deadline - monotonic(), 0))
    if not found:
        raise TransactionalPushDeadlineExceeded("The push request ran past its deadline")
    if isinstance(found[0], OSError):
        raise requests.ConnectionError(str(found[0])) from found[0]
    return found[0]


def _left_of(deadline: float) -> float:
    left = deadline - monotonic()
    if left <= 0:
        raise TransactionalPushDeadlineExceeded("The push request ran past its deadline")
    return left


def _post_within_deadline(url: str, *, data: bytes, headers: dict[str, str], deadline: float) -> requests.Response:
    """POST on a connection of its own that gives up at `deadline`. Requests only times out a silent socket, so an
    answer whose headers or body trickle in could hold the worker much longer. A redirect is returned unread."""
    left = deadline - monotonic()
    if left <= 0:
        raise TransactionalPushDeadlineExceeded("The push request ran past its deadline")
    parts = urlsplit(url)
    connection_class = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_class(
        parts.hostname or "", parts.port, timeout=min(TRANSACTIONAL_PUSH_CONNECT_TIMEOUT_SECONDS, left)
    )
    connection.response_class = _response_reading_until(deadline)
    port = parts.port or connection.default_port
    *_, address = _resolve_within(parts.hostname or "", port, deadline)
    # Connects to the address already found, within what the lookup left of the deadline. TLS still checks the
    # certificate against the host name.
    connection._create_connection = (  # type: ignore[attr-defined]
        lambda _address, _timeout, source_address=None: socket.create_connection(
            address[:2], min(TRANSACTIONAL_PUSH_CONNECT_TIMEOUT_SECONDS, _left_of(deadline)), source_address
        )
    )
    answer: http.client.HTTPResponse | None = None
    try:
        connection.connect()
        if connection.sock is not None:
            connection.sock.settimeout(_left_of(deadline))
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        connection.request("POST", path, body=data, headers=headers)
        answer = connection.getresponse()
        content = b""
        if not 300 <= answer.status < 400:
            content = answer.read(TRANSACTIONAL_PUSH_MAX_RESPONSE_BYTES + 1)
            if len(content) > TRANSACTIONAL_PUSH_MAX_RESPONSE_BYTES:
                raise requests.ConnectionError("The push answer is larger than expected")
    except (OSError, http.client.HTTPException) as e:
        if monotonic() >= deadline:
            raise TransactionalPushDeadlineExceeded("The push request ran past its deadline") from e
        if isinstance(e, TimeoutError):
            raise requests.ReadTimeout(str(e)) from e
        raise requests.ConnectionError(str(e)) from e
    finally:
        # A response read to its end on a closing connection owns the socket, so closing the connection alone leaks it.
        if answer is not None:
            answer.close()
        connection.close()
    assert answer is not None
    response = requests.Response()
    response.status_code = answer.status
    response.headers = CaseInsensitiveDict(answer.getheaders())
    response._content = content
    response.encoding = "utf-8"
    response.url = url
    return response


def send_accepted_transactional_email(
    team_id: int, hog_flow_id: str, payload: dict, *, timeout: float = 10
) -> requests.Response:
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/transactional_email/send",
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_mint_transactional_email_jwt(team_id, hog_flow_id=hog_flow_id, kind='code_send')}",
        },
        timeout=timeout,
    )


def send_transactional_email_batch(
    team_id: int, hog_flow_id: str, payload: dict, *, timeout: float = 30
) -> requests.Response:
    return _post_transactional_email_batch(
        f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/transactional_email/batch",
        _mint_transactional_email_jwt(team_id, hog_flow_id=hog_flow_id, kind="template_batch"),
        payload,
        timeout,
    )


def send_accepted_transactional_email_batch(
    team_id: int, hog_flow_id: str, payload: dict, *, timeout: float = 30
) -> requests.Response:
    return _post_transactional_email_batch(
        f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/transactional_email/send/batch",
        _mint_transactional_email_jwt(team_id, hog_flow_id=hog_flow_id, kind="code_send_batch"),
        payload,
        timeout,
    )


def _post_transactional_email_batch(path: str, token: str, payload: dict, timeout: float) -> requests.Response:
    return internal_requests.post(
        CDP_API_URL + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        timeout=timeout,
    )


def prepare_transactional_email_attachment_uploads(
    team_id: int, payload: dict, *, timeout: float = 10
) -> requests.Response:
    """Ask where to upload each of a send's files. 200 answers each file as present or with a signed PUT."""
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/transactional_email/attachments/uploads",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_mint_transactional_email_jwt(team_id, kind='attachment_upload')}",
        },
        timeout=timeout,
    )


def resume_hog_flow_batch_job(team_id: int, hog_flow_id: str, batch_job_id: str) -> requests.Response:
    """Wake a batch run's resolver, parked until its realtime cohort finished calculating. The JSON
    `outcome` is `resumed` or `already_resumed` on success; a 409 means the resolver isn't parked."""
    if not WORKFLOWS_RESUME_BATCH_JWT_PURPOSE.enabled():
        raise RuntimeError("WORKFLOWS_STEP_RESUME_JWT_SECRET is not configured — cannot resume a batch run")
    token = WORKFLOWS_RESUME_BATCH_JWT_PURPOSE.mint(
        {"team_id": team_id, "hog_flow_id": hog_flow_id, "batch_job_id": batch_job_id}
    )
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/batch_jobs/{batch_job_id}/resume",
        json={},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )


def cancel_hog_flow_invocations(team_id: int, hog_flow_id: str, payload: dict) -> requests.Response:
    """Flag a workflow's in-flight invocations for cancellation. `payload` carries exactly one
    selector: {"invocation_ids": [...]} or {"all": true}. The Node side only marks rows and wakes
    parked ones — the workers terminate them with lifecycle rows and metrics — so a `done: false`
    response just means another call is needed for the rest. The timeout covers the endpoint's
    worst-case chunked sweep (chunk sleeps + UPDATEs)."""
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/invocations/cancel",
        json=payload,
        headers={"Authorization": f"Bearer {_mint_cancel_invocations_jwt(team_id, hog_flow_id)}"},
        timeout=30,
    )


def get_hog_function_status(team_id: int, hog_function_id: UUIDT) -> requests.Response:
    return internal_requests.get(
        CDP_API_URL + f"/api/projects/{team_id}/hog_functions/{hog_function_id}/status",
        headers=get_internal_api_headers(),
    )


def patch_hog_function_status(team_id: int, hog_function_id: UUIDT, state: int) -> requests.Response:
    return internal_requests.patch(
        CDP_API_URL + f"/api/projects/{team_id}/hog_functions/{hog_function_id}/status",
        json={"state": state},
        headers=get_internal_api_headers(),
    )


def generate_messaging_preferences_token(team_id: int, identifier: str) -> str:
    payload = {"team_id": team_id, "identifier": identifier}
    response = internal_requests.post(
        CDP_API_URL + "/api/messaging/generate_preferences_token",
        json=payload,
        headers=get_internal_api_headers(),
    )
    if response.status_code == 200:
        return response.json().get("token")
    return ""


# A preferences token is a three-segment base64url JWT. The charset has no path separators, so a
# conforming token cannot alter the request path when interpolated below. Reject anything else
# before the call, so an unauthenticated caller can't steer this internal, secret-bearing request
# at another CDP endpoint (requests collapses `..` path segments).
_PREFERENCES_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _invalid_token_response() -> requests.Response:
    response = requests.Response()
    response.status_code = 400
    response._content = json.dumps({"error": "Invalid recipient token"}).encode()
    response.headers["Content-Type"] = "application/json"
    return response


def validate_messaging_preferences_token(token: str) -> requests.Response:
    if not isinstance(token, str) or not _PREFERENCES_TOKEN_RE.fullmatch(token):
        return _invalid_token_response()
    return internal_requests.get(
        CDP_API_URL + f"/api/messaging/validate_preferences_token/{token}",
        headers=get_internal_api_headers(),
    )


def get_hog_function_templates() -> requests.Response:
    return internal_requests.get(
        CDP_API_URL + "/api/hog_function_templates",
        headers=get_internal_api_headers(),
    )


def create_batch_hog_flow_job_invocation(
    team_id: int,
    hog_flow_id: UUIDT,
    batch_job_id: UUIDT,
    max_audience_size: int | None = None,
    filters: dict | None = None,
    realtime_cohort: dict | None = None,
    audience_snapshot: dict | None = None,
) -> requests.Response:
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/hog_flows/{hog_flow_id}/batch_invocations/{batch_job_id}",
        json={
            "max_audience_size": max_audience_size,
            "filters": filters,
            "realtime_cohort": realtime_cohort,
            "audience_snapshot": audience_snapshot,
        },
        headers=get_internal_api_headers(),
        # A run waits on this call while it is created, so a stalled CDP API must not hold it open.
        timeout=30,
    )


def rerun_hog_invocations(
    team_id: int,
    function_kind: str,
    function_id: str,
    payload: dict,
) -> requests.Response:
    """
    Trigger a rerun of past hog function / hog flow invocations.

    `payload` is one of:
      - {"invocation_ids": ["uuid", ...]}                   -> rerun these specific runs
      - {"filter": {"window_start": "...", "window_end": "...", "status": [...], ...}}

    The Node side (`nodejs/src/cdp/rerun`) reads the matching rows from
    `hog_invocation_results`, rehydrates the invocation from the stored
    `invocation_globals`, and re-enqueues onto cyclotron with `is_retry=1`.
    """
    logger.info(
        "Triggering rerun of hog invocations",
        function_kind=function_kind,
        function_id=function_id,
    )
    return internal_requests.post(
        CDP_API_URL + f"/api/projects/{team_id}/{function_kind}s/{function_id}/rerun",
        json=payload,
        headers=get_internal_api_headers(),
        # The call only enqueues a wrapper job, so a stalled CDP API must not hold a replay of many functions open.
        timeout=30,
    )


def get_plugin_server_status() -> requests.Response:
    return internal_requests.get(CDP_API_URL + f"/_health")
