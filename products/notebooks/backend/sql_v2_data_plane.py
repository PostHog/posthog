"""The SQLV2 data plane: the sandbox's read path to PostHog data.

Token-authed sandbox -> backend endpoints (like the result callback, plain
function views, no session). The sandbox never parses HogQL — it sends the query
text here; parsing, access control, and execution all stay backend-side.

Queries run through the async query manager (the same Celery-backed path insights
and the SQL editor use), so no web worker ever waits on ClickHouse:

- `POST .../data_plane/query/` validates and enqueues, returning 202 {query_id}.
- `GET .../data_plane/query/<query_id>/` returns 202 while the Celery worker is
  still executing, and the rows as an Arrow stream once complete. The kernel's
  background thread polls this — invisible to the user, who already waits on the
  run callback or the page response.

Wired in posthog/urls.py at internal/notebooks/data_plane/query/. The heartbeat a long cell
sends while it runs lives in presentation/views/sandbox_heartbeat.py.
"""

import json
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema
from prometheus_client import Counter
from rest_framework.exceptions import PermissionDenied

from posthog.hogql.database.database import (
    READ_SCOPES_RECORDED_QUERY_STATUS_LABEL,
    access_controlled_posthog_tables,
    credential_denied_scopes,
)
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.parser import parse_select

from posthog.clickhouse.client.execute_async import QueryNotFoundError, enqueue_process_query_task, get_query_status
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.models import Team, User
from posthog.query_status_access import assert_read_scopes_readable, read_scopes_from_labels

from products.notebooks.backend import frame_store
from products.notebooks.backend.models import KernelRuntime, Notebook, NotebookNodeRun
from products.notebooks.backend.sql_v2 import (
    DELIVERY_INLINE,
    DELIVERY_OBJECT_RELAY,
    DataPlaneClaims,
    SQLV2KernelNotRunning,
    interrupt_sql_v2_run,
    is_frame_store_ch_writes_enabled,
    is_frame_store_enabled,
    verify_data_plane_token,
)
from products.notebooks.backend.sql_v2_direct import apply_page_bounds
from products.notebooks.backend.sql_v2_runs import (
    kernel_read_scopes,
    record_kernel_read_scopes,
    run_credential_denied_scopes,
    touch_run_progress,
)
from products.notebooks.backend.sql_v2_serializers import NotebookSQLV2DataPlaneRequestSerializer

logger = structlog.get_logger(__name__)

ARROW_STREAM_CONTENT_TYPE = "application/vnd.apache.arrow.stream"

FRAME_STORE_FALLBACK_COUNTER = Counter(
    "posthog_notebooks_frame_store_fallback_inline",
    "Number of object-delivery requests that fell back to the inline (Redis) path.",
    # `not_in_rollout` is expected while the flag ramps; `not_configured` means the
    # deployment cannot serve objects at all and should be near zero once provisioned.
    labelnames=["reason"],
)


def _rows_to_arrow_bytes(
    columns: list[str], rows: list[tuple[Any, ...]], types: list[list[str]] | None = None
) -> bytes:
    import pyarrow as pa  # noqa: PLC0415 — keeps the heavy dep off the urls.py import path

    # Column-by-column with a per-column string fallback: HogQL results can contain
    # values Arrow can't infer (UUIDs, mixed types, tuples) and one odd column must
    # not fail the whole response.
    arrays = []
    for index in range(len(columns)):
        values = [row[index] for row in rows]
        try:
            arrays.append(pa.array(values))
        except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError):
            arrays.append(pa.array([None if value is None else str(value) for value in values], type=pa.string()))
    table = pa.Table.from_arrays(arrays, names=columns)
    # Carry the HogQL/ClickHouse type names alongside the Arrow schema — the FE viz
    # layer needs them (numeric/date axis detection) and Arrow types are lossier.
    if types:
        table = table.replace_schema_metadata({"hogql_types": json.dumps(types)})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def record_sandbox_heartbeat(token: str) -> bool:
    """Reset the watchdog clock of the run a data-plane token names; return whether the token is valid."""
    try:
        claims = verify_data_plane_token(token)
    except signing.BadSignature:
        return False
    # A cell that computes without reading data makes no data-plane fetches, so without this
    # its only sign of life would be the final callback, and the watchdog would fail it first.
    if claims.run_id:
        try:
            denied = run_credential_denied_scopes(claims.team_id, claims.run_id)
            _assert_kernel_data_still_readable(claims.team_id, claims.run_id, claims.runtime_id, denied)
        except PermissionDenied:
            # A refused run is never renewed, so the watchdog fails it and frees its slots even if the cell
            # ignores the interrupt; it can't read data meanwhile.
            _interrupt_refused_run(claims.team_id, claims.run_id, claims.runtime_id)
            return True
        touch_run_progress(claims.team_id, claims.notebook_short_id, claims.run_id)
    return True


def _assert_kernel_data_still_readable(
    team_id: int, run_id: str, token_runtime_id: str | None, denied: frozenset[str]
) -> None:
    """Raise `PermissionDenied` when the kernel caches data the run may no longer read.

    The kernel uses cached frames without another fetch, and other executions on the same kernel can add
    frames after dispatch, so only this check catches either. The token's kernel is the one running the
    cell, even after a retry repoints the run.
    """
    run = NotebookNodeRun.objects.for_team(team_id).filter(id=run_id).select_related("team", "user").first()
    # HogQL cells run in the data plane, not the kernel, so they can't use its frames.
    if run is None or run.node_type not in (NotebookNodeRun.NodeType.PYTHON, NotebookNodeRun.NodeType.DUCKDB):
        return
    read_scopes = kernel_read_scopes(team_id, UUID(token_runtime_id) if token_runtime_id else run.kernel_runtime_id)
    if not denied.isdisjoint(read_scopes):
        raise PermissionDenied("The credential that started this run can't read data its kernel holds.")
    if run.user is not None:
        assert_read_scopes_readable(read_scopes, run.team, run.user)


_REFUSED_RUN_INTERRUPT_TTL_SECONDS = 60


def _interrupt_refused_run(team_id: int, run_id: str, runtime_id: str | None) -> None:
    """Ask the kernel to stop a refused run, at most once a minute however many heartbeats arrive."""
    claim = f"notebook_refused_run_interrupt:{team_id}:{run_id}:{runtime_id}"
    if cache.add(claim, 1, timeout=_REFUSED_RUN_INTERRUPT_TTL_SECONDS):
        _send_refused_run_interrupt(team_id, run_id, runtime_id)


def _send_refused_run_interrupt(team_id: int, run_id: str, runtime_id: str | None) -> bool:
    runs = NotebookNodeRun.objects.for_team(team_id).filter(id=run_id)
    if not runtime_id:
        runs = runs.filter(status=NotebookNodeRun.Status.RUNNING)
    # With a signed runtime, a terminal row is still interrupted: a lost dispatch acknowledgement can fail the
    # row while the kernel keeps executing the cell.
    run = runs.select_related("notebook", "user").first()
    if run is None or run.node_type == NotebookNodeRun.NodeType.HOGQL:
        return False
    runtime = None
    if runtime_id:
        # nosemgrep: idor-lookup-without-user-and-team (internal data-plane path; the signed token names this kernel)
        runtime = KernelRuntime.objects.filter(id=runtime_id, team_id=team_id).first()
        if runtime is None:
            return False
    try:
        return bool(interrupt_sql_v2_run(run.notebook, run.user, run, runtime))
    except SQLV2KernelNotRunning:
        logger.warning("notebook_refused_run_interrupt_unreachable", run_id=run_id, team_id=team_id)
        return False


def _verify_request_token(request: HttpRequest) -> DataPlaneClaims | JsonResponse:
    authorization = request.headers.get("Authorization", "")
    token = authorization[len("Bearer ") :].strip() if authorization.startswith("Bearer ") else ""
    if not token:
        return JsonResponse({"error": "Missing authorization bearer token"}, status=401)
    try:
        return verify_data_plane_token(token)
    except signing.BadSignature:
        return JsonResponse({"error": "Invalid data-plane token"}, status=401)


@extend_schema(
    tags=["notebooks"],
    request=NotebookSQLV2DataPlaneRequestSerializer,
    responses={
        202: OpenApiResponse(description="Query accepted; poll the status endpoint with the returned query_id"),
        400: OpenApiResponse(description="Invalid request body or HogQL syntax error"),
        401: OpenApiResponse(description="Missing or invalid data-plane token"),
        404: OpenApiResponse(description="Notebook not found"),
    },
    summary="SQLV2 data-plane query",
    description=(
        "Internal endpoint the notebook sandbox POSTs HogQL to. Authenticated with the signed "
        "data-plane token minted at run dispatch (no session). Validates and enqueues the query "
        "for the notebook's team via the async query manager — HogQL access controls apply — "
        "and returns a query_id for the sandbox to poll."
    ),
)
def notebook_sql_v2_data_plane(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    claims = _verify_request_token(request)
    if isinstance(claims, JsonResponse):
        return claims

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON body"}, status=400)

    serializer = NotebookSQLV2DataPlaneRequestSerializer(data=body)
    if not serializer.is_valid():
        # The error string is what the kernel surfaces to the user, so make it say which field failed.
        detail = "; ".join(
            f"{field}: {' '.join(str(error) for error in errors)}" for field, errors in serializer.errors.items()
        )
        return JsonResponse({"error": f"Invalid request body — {detail}", "detail": serializer.errors}, status=400)
    data = serializer.validated_data

    if not Notebook.objects.filter(team_id=claims.team_id, short_id=claims.notebook_short_id).exists():
        return JsonResponse({"error": "Notebook not found"}, status=404)

    # Before the progress write, so a refused run doesn't keep its watchdog clock and slots alive.
    try:
        denied_scopes = run_credential_denied_scopes(claims.team_id, claims.run_id)
        if claims.run_id:
            _assert_kernel_data_still_readable(claims.team_id, claims.run_id, claims.runtime_id, denied_scopes)
    except PermissionDenied as error:
        return JsonResponse({"error": str(error.detail)}, status=403)

    # This request is the kernel's only observable sign of life during a run, so it resets the
    # run's watchdog clock. A python cell materializes one input per upstream node, one after
    # another, and without this the watchdog would count that whole sequence against a single
    # budget and fail a cell that is working correctly.
    if claims.run_id:
        touch_run_progress(claims.team_id, claims.notebook_short_id, claims.run_id)
    team = Team.objects.get(id=claims.team_id)
    user = User.objects.filter(id=claims.user_id).first() if claims.user_id else None

    try:
        # Validate the user's HogQL up front so syntax errors fail here with a clear
        # message instead of surfacing through the async status.
        parse_select(data["query"])
    except ExposedHogQLError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    bounded = apply_page_bounds(data["query"], limit=data["limit"], offset=data["offset"])

    if data["delivery"] == "object":
        # The `notebooks-frame-store` flag carries the rollout on its own; the only other
        # condition is that the deployment has object storage to write to. Failing either
        # falls through to the inline transport below, which is correct for any user but
        # clamped at the async row ceiling. DEBUG stands in for the flag so local dev takes the object
        # path without a flag on whichever project this instance sends analytics to.
        frame_store_configured = frame_store.is_enabled()
        if frame_store_configured and (settings.DEBUG or is_frame_store_enabled(user)):
            # Whole-frame materialization: stream the result to object storage via a
            # Temporal worker; the poll answers with a 302 to a presigned URL. The
            # frame_materialize module is imported lazily — it pulls temporalio and the
            # worker ClickHouse client, which must stay off the urls.py import path.
            from products.notebooks.backend.temporal.frame_materialize import (  # noqa: PLC0415
                enqueue_frame_materialization,
            )

            try:
                with tags_context(product=Product.NOTEBOOKS, feature=Feature.QUERY, team_id=team.id):
                    status = enqueue_frame_materialization(
                        team=team,
                        user_id=user.id if user else None,
                        notebook_short_id=claims.notebook_short_id,
                        query=bounded,
                        ch_writes=is_frame_store_ch_writes_enabled(user),
                        credential_denied_scopes=denied_scopes,
                        _test_only_inline=settings.TEST,
                    )
            except Exception:
                logger.exception(
                    "notebook_frame_materialize_enqueue_failed", notebook_short_id=claims.notebook_short_id
                )
                return JsonResponse({"error": "Query could not be scheduled."}, status=500)
            return JsonResponse({"query_id": status.id, "delivery": DELIVERY_OBJECT_RELAY}, status=202)
        if frame_store_configured:
            # The environment is provisioned but this user is outside the rollout, which is
            # the expected state for most users while the flag ramps. Counted, not logged:
            # at warning level this would drown the misconfiguration case below.
            FRAME_STORE_FALLBACK_COUNTER.labels(reason="not_in_rollout").inc()
        else:
            # Degraded mode: the cell still runs over the inline (Redis) transport, clamped
            # at the async row ceiling, instead of hard-failing. Loud on purpose, because a
            # deployment with the flag on and no object storage cannot serve a frame at all.
            FRAME_STORE_FALLBACK_COUNTER.labels(reason="not_configured").inc()
            logger.warning(
                "notebook_frame_store_fallback_inline",
                notebook_short_id=claims.notebook_short_id,
                team_id=claims.team_id,
                object_storage_enabled=settings.OBJECT_STORAGE_ENABLED,
            )

    try:
        with (
            tags_context(product=Product.NOTEBOOKS, feature=Feature.QUERY, team_id=team.id),
            credential_denied_scopes(denied_scopes),
        ):
            status = enqueue_process_query_task(
                team=team,
                user_id=user.id if user else None,
                query_json={"kind": "HogQLQuery", "query": bounded},
                # Dispatch normally rides transaction.on_commit, which never fires inside
                # a test transaction — run inline there, like the manager's own tests do.
                _test_only_bypass_celery=settings.TEST,
            )
    except Exception:
        logger.exception("notebook_sql_v2_data_plane_enqueue_failed", notebook_short_id=claims.notebook_short_id)
        return JsonResponse({"error": "Query could not be scheduled."}, status=500)

    # Reached either because the caller wanted inline delivery or because an object request
    # fell through the two gates above, so this is also the honest label for a fallback.
    return JsonResponse({"query_id": status.id, "delivery": DELIVERY_INLINE}, status=202)


@extend_schema(
    tags=["notebooks"],
    responses={
        (200, ARROW_STREAM_CONTENT_TYPE): OpenApiResponse(description="Query result as an Arrow IPC stream"),
        202: OpenApiResponse(description="Query is still running"),
        302: OpenApiResponse(description="Object-delivery result; Location is a short-lived presigned download URL"),
        400: OpenApiResponse(description="Query failed"),
        401: OpenApiResponse(description="Missing or invalid data-plane token"),
        404: OpenApiResponse(description="Query not found or expired"),
    },
    summary="SQLV2 data-plane query status",
    description=(
        "Internal endpoint the notebook sandbox polls for an enqueued data-plane query. "
        "Returns 202 while the query runs; once complete, inline deliveries return the rows "
        "as an Arrow IPC stream and object deliveries return a 302 redirect to a presigned "
        "download URL for the same bytes."
    ),
)
def notebook_sql_v2_data_plane_status(request: HttpRequest, query_id: str) -> HttpResponse:
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    claims = _verify_request_token(request)
    if isinstance(claims, JsonResponse):
        return claims

    try:
        # Before the status is read, so a revoked run learns nothing, not even whether its query is still running.
        denied_scopes = run_credential_denied_scopes(claims.team_id, claims.run_id)
        if claims.run_id:
            _assert_kernel_data_still_readable(claims.team_id, claims.run_id, claims.runtime_id, denied_scopes)
    except PermissionDenied as error:
        return JsonResponse({"error": str(error.detail)}, status=403)

    try:
        status = get_query_status(team_id=claims.team_id, query_id=query_id)
    except QueryNotFoundError:
        return JsonResponse({"error": "Query not found or expired"}, status=404)

    if not status.complete:
        return JsonResponse({"status": "running"}, status=202)
    if status.error:
        return JsonResponse({"error": status.error_message or "Query execution failed."}, status=400)
    labels = status.labels or []
    # A status without the marker came from a producer that recorded nothing, so it may hold any gated rows.
    read_scopes: set[str] = (
        read_scopes_from_labels(labels)
        if READ_SCOPES_RECORDED_QUERY_STATUS_LABEL in labels
        else set[str](access_controlled_posthog_tables().values())
    )
    if read_scopes:
        user = User.objects.filter(id=claims.user_id).first() if claims.user_id else None
        try:
            assert_read_scopes_readable(read_scopes, Team.objects.get(id=claims.team_id), user)
            if not read_scopes.isdisjoint(denied_scopes):
                raise PermissionDenied("The credential that started this run can't read this data.")
        except PermissionDenied as error:
            return JsonResponse({"error": str(error.detail)}, status=403)
        # The kernel keeps these rows past this response, so its outputs must stay gated on them.
        if not claims.run_id or not record_kernel_read_scopes(
            claims.team_id, claims.run_id, read_scopes, claims.runtime_id
        ):
            return JsonResponse(
                {"error": "Couldn't find the notebook kernel this query belongs to. Run the cell again."}, status=403
            )

    results: dict[str, Any] = status.results or {}

    object_key = results.get("object_key")
    if object_key:
        # Object delivery: the status carries a pointer, not rows. The token was verified
        # above; presign_get additionally refuses keys outside this team's prefix. The
        # presigned URL is a bearer secret — it must never be logged.
        try:
            # Sign against the bucket the writer recorded. A status written before a bucket
            # change still points at the old bucket, and signing it against the new one
            # would 404 every frame materialized in the window before that deploy.
            recorded_bucket = results.get("bucket")
            presigned_url = frame_store.presign_get(
                str(object_key), claims.team_id, bucket=str(recorded_bucket) if recorded_bucket else None
            )
        except frame_store.FrameStoreError:
            logger.exception("notebook_frame_presign_failed", team_id=claims.team_id, query_id=query_id)
            return JsonResponse({"error": "The frame download could not be prepared. Try re-running."}, status=500)
        return HttpResponseRedirect(presigned_url)

    columns = [str(column) for column in (results.get("columns") or [])]
    types = [[str(name), str(type_name)] for name, type_name in (results.get("types") or [])]
    payload = _rows_to_arrow_bytes(columns, results.get("results") or [], types)
    return HttpResponse(payload, content_type=ARROW_STREAM_CONTENT_TYPE)
