"""Python adapter for the warehouse deferred-UUID deletion worker.

The worker is a subprocess that reads one contract-v2 JSON request on stdin and writes one
contract-v2 JSON result on stdout. This module claims one warehouse batch from the Postgres queue,
persists prepared and recovery evidence before crossing the commit boundary, invokes the worker in
prepare, commit, or recover mode, validates the exact result binding, and only then verifies and
acknowledges the claimed queue keys.
"""

import os
import re
import json
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from urllib.parse import quote
from uuid import UUID

from django.utils import timezone

import dagster
import pydantic
import requests

from posthog.dataclasses import frozen
from posthog.models.deferred_uuid_deletion import (
    WAREHOUSE_QUEUE_STORE_ID,
    BatchNotFound,
    ClaimedBatch,
    OperationClosed,
    OperationExpired,
    OperationIncomplete,
    RecoveryEvidenceMismatch,
    RecoveryStateConflict,
    StoreOffline,
    UnknownStore,
    acknowledge_batch,
    claim_batch,
    close_operation,
    ensure_batch_recovery_evidence,
    ensure_store,
    format_rfc3339_utc,
    get_batch_recovery_state,
    normalize_cutoff,
    persist_batch_prepared_state,
    record_batch_recovery_state,
    selection_digest,
    verify_batch,
)
from posthog.security.outbound_proxy import internal_requests_session

CONTRACT_VERSION = 2
MODES = ("prepare", "commit", "recover")
EXPECTED_TABLES = ("events", "events_tails")
DEFAULT_CATALOG = "posthog"
DEFAULT_NAMESPACE = "posthog"
DEFAULT_WORKER_COMMAND = "hoglake-deletion-worker"
REPLAN_REASONS = ("stale_first_commit", "stale_no_work")
_ERROR_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class WarehouseDeletionAdapterError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@frozen
class WarehouseDeletionWorkerConfig:
    command: tuple[str, ...] = (DEFAULT_WORKER_COMMAND,)
    hoglake_url: str = ""
    catalog: str = DEFAULT_CATALOG
    namespace: str = DEFAULT_NAMESPACE
    token: str | None = None
    timeout_seconds: float = 1800.0
    environment: Mapping[str, str] | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "WarehouseDeletionWorkerConfig":
        env = os.environ if environ is None else environ
        command = tuple(shlex.split(env.get("HOGLAKE_DELETION_WORKER_COMMAND") or DEFAULT_WORKER_COMMAND))
        if not command:
            raise WarehouseDeletionAdapterError("configuration_error")
        token = env.get("HOGLAKE_DELETION_TOKEN") or ""
        token_file = env.get("HOGLAKE_DELETION_TOKEN_FILE") or ""
        if token and token_file:
            raise WarehouseDeletionAdapterError("configuration_error")
        if token_file:
            try:
                with open(token_file) as handle:
                    token = handle.read().strip()
            except OSError as error:
                raise WarehouseDeletionAdapterError("configuration_error") from error
        return cls(
            command=command,
            hoglake_url=(env.get("HOGLAKE_DELETION_URL") or "").strip(),
            catalog=(env.get("HOGLAKE_DELETION_CATALOG") or DEFAULT_CATALOG).strip(),
            namespace=(env.get("HOGLAKE_DELETION_NAMESPACE") or DEFAULT_NAMESPACE).strip(),
            token=token or None,
        )


@frozen
class WarehouseDeletionBatchOutcome:
    claimed: bool
    acknowledged: bool
    batch_id: int | None
    exit_code: int | None
    worker_acknowledged: bool | None
    error_code: str | None


@frozen
class WarehouseDeletionResultCheck:
    outcome: str
    error_code: str | None
    prepared_attempt: dict[str, object] | None
    recovery: dict[str, object] | None
    replan_safe: bool = False
    replan_reason: str | None = None


def _canonical_uuid(value: object) -> str:
    try:
        parsed = UUID(str(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise WarehouseDeletionAdapterError("invalid_selection") from error
    if parsed.int == 0:
        raise WarehouseDeletionAdapterError("invalid_selection")
    return str(parsed)


def _canonical_table_uuid(value: object) -> str:
    try:
        parsed = UUID(str(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise WarehouseDeletionAdapterError("expected_tables_invalid") from error
    if parsed.int == 0:
        raise WarehouseDeletionAdapterError("expected_tables_invalid")
    return str(parsed)


def _normalize_expected_tables(expected_tables: Sequence[Mapping[str, object]]) -> list[dict[str, str]]:
    if len(expected_tables) != len(EXPECTED_TABLES):
        raise WarehouseDeletionAdapterError("expected_tables_invalid")
    by_table: dict[str, str] = {}
    for item in expected_tables:
        table = item.get("table")
        if not isinstance(table, str) or table not in EXPECTED_TABLES or table in by_table:
            raise WarehouseDeletionAdapterError("expected_tables_invalid")
        by_table[table] = _canonical_table_uuid(item.get("table_uuid"))
    if set(by_table) != set(EXPECTED_TABLES):
        raise WarehouseDeletionAdapterError("expected_tables_invalid")
    return [{"table": table, "table_uuid": by_table[table]} for table in EXPECTED_TABLES]


def build_warehouse_deletion_request(
    claim: ClaimedBatch,
    expected_tables: Sequence[Mapping[str, object]],
    *,
    mode: str = "prepare",
    prepared_attempt: Mapping[str, object] | None = None,
    recovery: Mapping[str, object] | None = None,
    catalog: str = DEFAULT_CATALOG,
    namespace: str = DEFAULT_NAMESPACE,
) -> dict[str, object]:
    if mode not in MODES or not catalog or not namespace:
        raise WarehouseDeletionAdapterError("invalid_request")
    if claim.store_id != WAREHOUSE_QUEUE_STORE_ID or claim.batch_id <= 0:
        raise WarehouseDeletionAdapterError("invalid_batch")
    if not claim.keys or not claim.cutoffs or claim.team_id <= 0:
        raise WarehouseDeletionAdapterError("invalid_selection")

    team_ids = {key.team_id for key in claim.keys} | {cutoff.team_id for cutoff in claim.cutoffs}
    if team_ids != {claim.team_id}:
        raise WarehouseDeletionAdapterError("invalid_selection")

    sealed_at = normalize_cutoff(claim.sealed_at)
    expires_at = normalize_cutoff(claim.expires_at)
    if expires_at <= sealed_at:
        raise WarehouseDeletionAdapterError("proof_invalid")

    sorted_keys = sorted(claim.keys, key=lambda key: (key.team_id, str(key.uuid), key.original_batch_id))
    key_pairs: set[tuple[int, str]] = set()
    claimed_keys: list[dict[str, object]] = []
    seen_triples: set[tuple[str, int, str]] = set()
    for key in sorted_keys:
        if key.team_id <= 0 or not key.original_batch_id:
            raise WarehouseDeletionAdapterError("invalid_selection")
        uuid_value = _canonical_uuid(key.uuid)
        triple = (key.original_batch_id, key.team_id, uuid_value)
        if triple in seen_triples:
            raise WarehouseDeletionAdapterError("invalid_selection")
        seen_triples.add(triple)
        key_pairs.add((key.team_id, uuid_value))
        claimed_keys.append({"original_batch_id": key.original_batch_id, "team_id": key.team_id, "uuid": uuid_value})

    sorted_cutoffs = sorted(claim.cutoffs, key=lambda cutoff: (cutoff.team_id, str(cutoff.uuid)))
    cutoff_pairs: set[tuple[int, str]] = set()
    cutoffs: list[dict[str, object]] = []
    for cutoff in sorted_cutoffs:
        if cutoff.team_id <= 0:
            raise WarehouseDeletionAdapterError("invalid_selection")
        uuid_value = _canonical_uuid(cutoff.uuid)
        cutoff_time = normalize_cutoff(cutoff.max_cutoff)
        if cutoff_time > sealed_at:
            raise WarehouseDeletionAdapterError("cutoff_after_seal")
        pair = (cutoff.team_id, uuid_value)
        if pair in cutoff_pairs:
            raise WarehouseDeletionAdapterError("invalid_selection")
        cutoff_pairs.add(pair)
        cutoffs.append({"team_id": cutoff.team_id, "uuid": uuid_value, "max_cutoff": format_rfc3339_utc(cutoff_time)})
    if key_pairs != cutoff_pairs:
        raise WarehouseDeletionAdapterError("invalid_selection")

    if mode == "prepare":
        if prepared_attempt is not None or recovery is not None:
            raise WarehouseDeletionAdapterError("invalid_request")
    elif mode == "commit":
        if not isinstance(prepared_attempt, Mapping) or recovery is not None:
            raise WarehouseDeletionAdapterError("invalid_request")
    else:
        if not isinstance(recovery, Mapping) or prepared_attempt is not None:
            raise WarehouseDeletionAdapterError("invalid_request")

    return {
        "contract_version": CONTRACT_VERSION,
        "mode": mode,
        "catalog": catalog,
        "namespace": namespace,
        "batch": {
            "store_id": claim.store_id,
            "batch_id": int(claim.batch_id),
            "operation_id": _canonical_uuid(claim.operation_id),
        },
        "proof": {
            "sealed_at": format_rfc3339_utc(sealed_at),
            "expires_at": format_rfc3339_utc(expires_at),
            "selection_digest": selection_digest(claim),
        },
        "selection": {"claimed_keys": claimed_keys, "cutoffs": cutoffs},
        "expected_tables": _normalize_expected_tables(expected_tables),
        "prepared_attempt": dict(prepared_attempt) if mode == "commit" and prepared_attempt is not None else None,
        "recovery": dict(recovery) if mode == "recover" and recovery is not None else None,
    }


def _safe_error_code(value: object) -> str:
    if isinstance(value, str) and _ERROR_CODE_PATTERN.fullmatch(value):
        return value
    return "worker_error"


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_nonnegative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_tables(request: Mapping[str, object], tables: object, snapshot_id: int) -> str | None:
    if not isinstance(tables, list) or len(tables) != len(EXPECTED_TABLES):
        return "partial_outcome"
    expected_map = {item["table"]: item["table_uuid"] for item in request["expected_tables"]}  # type: ignore[index]
    seen: set[str] = set()
    snapshot_ids: set[int] = set()
    for table in tables:
        if not isinstance(table, dict):
            return "partial_outcome"
        if set(table) != {
            "table",
            "table_uuid",
            "files_scanned",
            "files_changed",
            "deleted_rows",
            "verified_snapshot_id",
            "verified",
        }:
            return "invalid_worker_result"
        name = table.get("table")
        if name not in EXPECTED_TABLES or name in seen:
            return "partial_outcome"
        seen.add(name)
        if table.get("table_uuid") != expected_map.get(name):
            return "table_generation_mismatch"
        if not _is_nonnegative_int(table.get("files_scanned")):
            return "invalid_worker_result"
        if not _is_nonnegative_int(table.get("files_changed")):
            return "invalid_worker_result"
        if not _is_nonnegative_int(table.get("deleted_rows")):
            return "invalid_worker_result"
        if table.get("verified") is not True:
            return "unverified_table"
        verified_snapshot_id = table.get("verified_snapshot_id")
        if not _is_positive_int(verified_snapshot_id):
            return "unverified_table"
        snapshot_ids.add(verified_snapshot_id)
    if seen != set(EXPECTED_TABLES):
        return "partial_outcome"
    if snapshot_ids != {snapshot_id}:
        return "unverified_table"
    return None


def _rejected(
    code: str, *, replan_safe: bool = False, replan_reason: str | None = None
) -> WarehouseDeletionResultCheck:
    return WarehouseDeletionResultCheck(
        outcome="rejected",
        error_code=code,
        prepared_attempt=None,
        recovery=None,
        replan_safe=replan_safe,
        replan_reason=replan_reason,
    )


def validate_warehouse_deletion_result(request: Mapping[str, object], result: object) -> WarehouseDeletionResultCheck:
    if not isinstance(result, dict):
        return _rejected("invalid_worker_result")
    if set(result) != {
        "contract_version",
        "mode",
        "catalog",
        "namespace",
        "batch",
        "proof",
        "expected_tables",
        "snapshot_id",
        "commit_snapshot_id",
        "acknowledged",
        "reconciliation_required",
        "replan_safe",
        "replan_reason",
        "prepared_attempt",
        "recovery",
        "tables",
        "error",
    }:
        return _rejected("invalid_worker_result")
    mode = request.get("mode")
    if result.get("contract_version") != CONTRACT_VERSION or mode not in MODES or result.get("mode") != mode:
        return _rejected("invalid_worker_result")
    if result.get("catalog") != request.get("catalog") or result.get("namespace") != request.get("namespace"):
        return _rejected("target_mismatch")
    if result.get("batch") != request["batch"]:
        return _rejected("batch_mismatch")
    if result.get("proof") != request["proof"]:
        return _rejected("proof_mismatch")
    if result.get("expected_tables") != request["expected_tables"]:
        return _rejected("expected_tables_mismatch")

    snapshot_id = result.get("snapshot_id")
    commit_snapshot_id = result.get("commit_snapshot_id")
    if not _is_nonnegative_int(snapshot_id) or not _is_nonnegative_int(commit_snapshot_id):
        return _rejected("invalid_worker_result")
    replan_safe = result.get("replan_safe")
    replan_reason = result.get("replan_reason")
    if not isinstance(replan_safe, bool):
        return _rejected("invalid_worker_result")
    if replan_reason is not None and (not isinstance(replan_reason, str) or replan_reason not in REPLAN_REASONS):
        return _rejected("invalid_worker_result")
    if replan_safe and replan_reason is None:
        return _rejected("invalid_worker_result")
    if not replan_safe and replan_reason is not None:
        return _rejected("invalid_worker_result")
    acknowledged = result.get("acknowledged")
    reconciliation_required = result.get("reconciliation_required")
    prepared_attempt = result.get("prepared_attempt")
    recovery = result.get("recovery")
    tables = result.get("tables")
    error = result.get("error")
    if not isinstance(acknowledged, bool) or not isinstance(reconciliation_required, bool):
        return _rejected("invalid_worker_result")
    if prepared_attempt is not None and not isinstance(prepared_attempt, dict):
        return _rejected("invalid_worker_result")
    if recovery is not None and not isinstance(recovery, dict):
        return _rejected("invalid_worker_result")
    if not isinstance(tables, list):
        return _rejected("invalid_worker_result")
    error_code: str | None = None
    if error is not None:
        if not isinstance(error, dict) or set(error) != {"code", "message"}:
            return _rejected("invalid_worker_result")
        if not isinstance(error.get("code"), str) or not isinstance(error.get("message"), str):
            return _rejected("invalid_worker_result")
        error_code = _safe_error_code(error.get("code"))

    if replan_safe:
        if (
            mode not in {"commit", "recover"}
            or acknowledged is not False
            or reconciliation_required is not False
            or prepared_attempt is not None
            or recovery is not None
            or tables
            or error_code != "stale_conflict"
        ):
            return _rejected("invalid_worker_result")
        if replan_reason == "stale_first_commit":
            if mode != "commit":
                return _rejected("invalid_worker_result")
            attempt = request.get("prepared_attempt")
            if not isinstance(attempt, dict) or attempt.get("has_work") is not True:
                return _rejected("invalid_worker_result")
        elif replan_reason == "stale_no_work":
            attempt = None
            if mode == "commit":
                attempt = request.get("prepared_attempt")
            else:
                requested_recovery = request.get("recovery")
                if isinstance(requested_recovery, dict):
                    attempt = requested_recovery.get("prepared_attempt")
            if mode == "commit" and not isinstance(attempt, dict):
                return _rejected("invalid_worker_result")
            if isinstance(attempt, dict) and attempt.get("has_work") is not False:
                return _rejected("invalid_worker_result")

    if mode == "prepare":
        if snapshot_id != 0 or commit_snapshot_id != 0:
            return _rejected("invalid_worker_result")
        if acknowledged is not False or reconciliation_required is not False or recovery is not None or tables:
            return _rejected("invalid_worker_result")
        if error is not None:
            if prepared_attempt is not None:
                return _rejected("invalid_worker_result")
            return _rejected(error_code or "worker_error")
        if not isinstance(prepared_attempt, dict):
            return _rejected("invalid_worker_result")
        return WarehouseDeletionResultCheck(
            outcome="prepared",
            error_code=None,
            prepared_attempt=dict(prepared_attempt),
            recovery=None,
        )

    if prepared_attempt is not None:
        return _rejected("invalid_worker_result")
    if acknowledged is True:
        if error is not None or reconciliation_required is not False or recovery is not None:
            return _rejected("invalid_worker_result")
        if snapshot_id <= 0:
            return _rejected("invalid_worker_result")
        table_error = _validate_tables(request, tables, snapshot_id)
        if table_error is not None:
            return _rejected(table_error)
        attempt = request.get("prepared_attempt") if mode == "commit" else None
        if mode == "recover":
            requested_recovery = request.get("recovery")
            attempt = requested_recovery.get("prepared_attempt") if isinstance(requested_recovery, dict) else None
        has_work = attempt.get("has_work") if isinstance(attempt, dict) else None
        if has_work is False:
            if commit_snapshot_id != 0:
                return _rejected("invalid_worker_result")
        else:
            if commit_snapshot_id <= 0 or commit_snapshot_id > snapshot_id:
                return _rejected("invalid_worker_result")
            if mode == "commit" and commit_snapshot_id != snapshot_id:
                return _rejected("invalid_worker_result")
        return WarehouseDeletionResultCheck(
            outcome="acknowledged", error_code=None, prepared_attempt=None, recovery=None
        )
    if acknowledged is False:
        if tables:
            return _rejected("partial_outcome")
        if reconciliation_required is True:
            if error is None:
                return _rejected("invalid_worker_result")
            return WarehouseDeletionResultCheck(
                outcome="recovery_required",
                error_code=error_code or "recovery_missing",
                prepared_attempt=None,
                recovery=dict(recovery) if isinstance(recovery, dict) else None,
            )
        if recovery is not None or error is None:
            return _rejected("invalid_worker_result")
        return _rejected(error_code or "worker_error", replan_safe=replan_safe, replan_reason=replan_reason)
    return _rejected("invalid_worker_result")


def resolve_expected_table_generations(
    config: WarehouseDeletionWorkerConfig, *, session: requests.Session | None = None
) -> list[dict[str, str]]:
    if not config.hoglake_url:
        raise WarehouseDeletionAdapterError("configuration_error")
    own_session = session is None
    http = session or internal_requests_session()
    headers = {"Accept": "application/json"}
    if config.token:
        headers["Authorization"] = f"Bearer {config.token}"
    base = config.hoglake_url.rstrip("/")
    try:
        tables: list[dict[str, str]] = []
        for table in EXPECTED_TABLES:
            url = (
                f"{base}/v1/catalogs/{quote(config.catalog, safe='')}"
                f"/namespaces/{quote(config.namespace, safe='')}/tables/{quote(table, safe='')}"
            )
            try:
                response = http.get(url, params={"totals": "false"}, headers=headers, timeout=60.0)
            except requests.RequestException as error:
                raise WarehouseDeletionAdapterError("table_generation_unavailable") from error
            if response.status_code != 200:
                raise WarehouseDeletionAdapterError("table_generation_unavailable")
            try:
                body = response.json()
            except ValueError as error:
                raise WarehouseDeletionAdapterError("table_generation_unavailable") from error
            if not isinstance(body, dict) or "table_uuid" not in body:
                raise WarehouseDeletionAdapterError("table_generation_unavailable")
            try:
                table_uuid = _canonical_table_uuid(body["table_uuid"])
            except WarehouseDeletionAdapterError as error:
                raise WarehouseDeletionAdapterError("table_generation_unavailable") from error
            tables.append({"table": table, "table_uuid": table_uuid})
        return tables
    finally:
        if own_session:
            http.close()


def invoke_warehouse_deletion_worker(
    request: Mapping[str, object], config: WarehouseDeletionWorkerConfig
) -> tuple[int, str]:
    if not config.command or not config.hoglake_url:
        raise WarehouseDeletionAdapterError("configuration_error")
    env = dict(os.environ if config.environment is None else config.environment)
    env["HOGLAKE_DELETION_URL"] = config.hoglake_url
    env["HOGLAKE_DELETION_CATALOG"] = config.catalog
    env["HOGLAKE_DELETION_NAMESPACE"] = config.namespace
    if config.token:
        env["HOGLAKE_DELETION_TOKEN"] = config.token
        env.pop("HOGLAKE_DELETION_TOKEN_FILE", None)
    try:
        # nosemgrep: python.django.security.injection.command.subprocess-injection.subprocess-injection -- operator-configured worker command, passed as an argv list with no shell
        completed = subprocess.run(
            list(config.command),
            input=json.dumps(request, separators=(",", ":")),
            text=True,
            capture_output=True,
            env=env,
            timeout=config.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise WarehouseDeletionAdapterError("worker_timeout") from error
    except OSError as error:
        raise WarehouseDeletionAdapterError("worker_launch_failed") from error
    return completed.returncode, completed.stdout


def _queue_error_code(error: Exception) -> str:
    if isinstance(error, OperationExpired):
        return "operation_expired"
    if isinstance(error, OperationClosed):
        return "operation_closed"
    if isinstance(error, StoreOffline):
        return "store_offline"
    if isinstance(error, RecoveryEvidenceMismatch):
        return "table_generation_mismatch"
    if isinstance(error, RecoveryStateConflict):
        return "state_conflict"
    if isinstance(error, (UnknownStore, BatchNotFound)):
        return "batch_not_found"
    if isinstance(error, WarehouseDeletionAdapterError):
        return error.code
    return "queue_error"


def _ambiguous_recovery(claim: ClaimedBatch, prepared_attempt: Mapping[str, object]) -> dict[str, object]:
    return {
        "kind": "ambiguous_commit",
        "revision_id": claim.selection_digest,
        "prepared_attempt": dict(prepared_attempt),
    }


def _record_blocked(
    batch_id: int,
    error_code: str,
    *,
    expected_status: str,
    expected_version: int,
    recovery: Mapping[str, object] | None = None,
) -> dict | None:
    try:
        return record_batch_recovery_state(
            WAREHOUSE_QUEUE_STORE_ID,
            batch_id,
            status="recovery_required",
            error_code=error_code,
            recovery=recovery,
            expected_status=expected_status,
            expected_version=expected_version,
        )
    except Exception:
        return None


@frozen
class _WorkerInvocation:
    exit_code: int | None
    check: WarehouseDeletionResultCheck | None
    worker_acknowledged: bool | None
    failure: str | None


def _invoke_mode(
    *,
    claim: ClaimedBatch,
    expected_tables: Sequence[Mapping[str, object]],
    config: WarehouseDeletionWorkerConfig,
    runner: Callable[[Mapping[str, object], WarehouseDeletionWorkerConfig], tuple[int, str]],
    mode: str,
    prepared_attempt: Mapping[str, object] | None = None,
    recovery: Mapping[str, object] | None = None,
) -> _WorkerInvocation:
    try:
        request = build_warehouse_deletion_request(
            claim,
            expected_tables,
            mode=mode,
            prepared_attempt=prepared_attempt,
            recovery=recovery,
            catalog=config.catalog,
            namespace=config.namespace,
        )
    except WarehouseDeletionAdapterError as error:
        return _WorkerInvocation(exit_code=None, check=None, worker_acknowledged=None, failure=error.code)
    try:
        exit_code, stdout = runner(request, config)
    except Exception as error:
        code = _queue_error_code(error)
        if code == "queue_error":
            code = "worker_invocation_failed"
        return _WorkerInvocation(exit_code=None, check=None, worker_acknowledged=None, failure=code)
    if exit_code != 0:
        return _WorkerInvocation(
            exit_code=exit_code, check=None, worker_acknowledged=None, failure="worker_exit_nonzero"
        )
    try:
        result = json.loads(stdout)
    except (TypeError, ValueError):
        return _WorkerInvocation(
            exit_code=exit_code, check=None, worker_acknowledged=None, failure="invalid_worker_result"
        )
    worker_acknowledged = result.get("acknowledged") if isinstance(result, dict) else None
    check = validate_warehouse_deletion_result(request, result)
    return _WorkerInvocation(
        exit_code=exit_code,
        check=check,
        worker_acknowledged=worker_acknowledged if isinstance(worker_acknowledged, bool) else None,
        failure=None,
    )


def _acknowledge_verified(claim: ClaimedBatch, *, exit_code: int) -> WarehouseDeletionBatchOutcome:
    try:
        verify_batch(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
        acknowledge_batch(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    except Exception as error:
        code = _queue_error_code(error)
        if code == "queue_error":
            code = "queue_error"
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=claim.batch_id,
            exit_code=exit_code,
            worker_acknowledged=True,
            error_code=code,
        )
    try:
        close_operation(claim.operation_id)
    except OperationIncomplete:
        pass
    return WarehouseDeletionBatchOutcome(
        claimed=True,
        acknowledged=True,
        batch_id=claim.batch_id,
        exit_code=exit_code,
        worker_acknowledged=True,
        error_code=None,
    )


def run_warehouse_deletion_batch(
    *,
    config: WarehouseDeletionWorkerConfig | None = None,
    limit: int = 10_000,
    expected_tables_resolver: Callable[[WarehouseDeletionWorkerConfig], Sequence[Mapping[str, object]]] | None = None,
    worker_runner: Callable[[Mapping[str, object], WarehouseDeletionWorkerConfig], tuple[int, str]] | None = None,
    now: Callable[[], datetime] | None = None,
) -> WarehouseDeletionBatchOutcome:
    try:
        worker_config = config or WarehouseDeletionWorkerConfig.from_env()
    except WarehouseDeletionAdapterError as error:
        return WarehouseDeletionBatchOutcome(
            claimed=False,
            acknowledged=False,
            batch_id=None,
            exit_code=None,
            worker_acknowledged=None,
            error_code=error.code,
        )
    clock = now or timezone.now
    try:
        ensure_store(WAREHOUSE_QUEUE_STORE_ID)
        claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, limit)
    except Exception as error:
        return WarehouseDeletionBatchOutcome(
            claimed=False,
            acknowledged=False,
            batch_id=None,
            exit_code=None,
            worker_acknowledged=None,
            error_code=_queue_error_code(error),
        )
    if claim is None:
        return WarehouseDeletionBatchOutcome(
            claimed=False,
            acknowledged=False,
            batch_id=None,
            exit_code=None,
            worker_acknowledged=None,
            error_code=None,
        )
    batch_id = claim.batch_id
    if clock() >= claim.expires_at:
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code="proof_expired",
        )

    resolver = expected_tables_resolver or (lambda cfg: resolve_expected_table_generations(cfg))
    try:
        expected_tables = resolver(worker_config)
        prepare_request = build_warehouse_deletion_request(
            claim,
            expected_tables,
            mode="prepare",
            catalog=worker_config.catalog,
            namespace=worker_config.namespace,
        )
    except WarehouseDeletionAdapterError as error:
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code=error.code,
        )
    digest = str(prepare_request["proof"]["selection_digest"])  # type: ignore[index]
    try:
        state = ensure_batch_recovery_evidence(
            WAREHOUSE_QUEUE_STORE_ID,
            batch_id,
            expected_tables=prepare_request["expected_tables"],  # type: ignore[arg-type]
            selection_digest=digest,
        )
    except Exception as error:
        code = _queue_error_code(error)
        if code == "table_generation_mismatch":
            current = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, batch_id)
            if current is not None and current.get("status") == "claimed":
                _record_blocked(
                    batch_id,
                    code,
                    expected_status="claimed",
                    expected_version=int(current.get("version", 0)),
                )
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code=code,
        )

    runner = worker_runner or invoke_warehouse_deletion_worker
    status = str(state.get("status") or "claimed")
    state_version = int(state.get("version", 0))
    prepared_attempt = state.get("prepared_attempt") if isinstance(state.get("prepared_attempt"), dict) else None
    recovery_state = state.get("recovery") if isinstance(state.get("recovery"), dict) else None

    if recovery_state is None and status in {"committing", "recovery_required"}:
        if prepared_attempt is None:
            default_code = "recovery_required" if status == "recovery_required" else "recovery_missing"
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=None,
                worker_acknowledged=None,
                error_code=str(state.get("error_code") or default_code),
            )
        recovery_state = _ambiguous_recovery(claim, prepared_attempt)
        try:
            updated = record_batch_recovery_state(
                WAREHOUSE_QUEUE_STORE_ID,
                batch_id,
                status="recovery_required",
                error_code=str(state.get("error_code") or "commit_ambiguous"),
                recovery=recovery_state,
                expected_status=status,
                expected_version=state_version,
            )
        except RecoveryStateConflict:
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=None,
                worker_acknowledged=None,
                error_code="state_conflict",
            )
        except Exception as error:
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=None,
                worker_acknowledged=None,
                error_code=_queue_error_code(error),
            )
        status = str(updated.get("status") or "recovery_required")
        state_version = int(updated.get("version", 0))

    if recovery_state is not None:
        if clock() >= claim.expires_at:
            _record_blocked(
                batch_id,
                "proof_expired",
                expected_status=status,
                expected_version=state_version,
            )
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=None,
                worker_acknowledged=None,
                error_code="proof_expired",
            )
        invocation = _invoke_mode(
            claim=claim,
            expected_tables=expected_tables,
            config=worker_config,
            runner=runner,
            mode="recover",
            recovery=recovery_state,
        )
        exit_code = invocation.exit_code
        check = invocation.check
        worker_ack = invocation.worker_acknowledged
        failure = invocation.failure
        if failure is not None or check is None:
            code = failure or "invalid_worker_result"
            _record_blocked(batch_id, code, expected_status=status, expected_version=state_version)
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code=code,
            )
        if check.outcome == "acknowledged":
            if clock() >= claim.expires_at:
                _record_blocked(
                    batch_id,
                    "proof_expired",
                    expected_status=status,
                    expected_version=state_version,
                )
                return WarehouseDeletionBatchOutcome(
                    claimed=True,
                    acknowledged=False,
                    batch_id=batch_id,
                    exit_code=exit_code,
                    worker_acknowledged=worker_ack,
                    error_code="proof_expired",
                )
            return _acknowledge_verified(claim, exit_code=exit_code or 0)
        if check.outcome == "recovery_required":
            code = check.error_code or "recovery_missing"
            _record_blocked(
                batch_id,
                code,
                recovery=check.recovery,
                expected_status=status,
                expected_version=state_version,
            )
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code=code,
            )
        code = check.error_code or "invalid_worker_result"
        _record_blocked(batch_id, code, expected_status=status, expected_version=state_version)
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=exit_code,
            worker_acknowledged=worker_ack,
            error_code=code,
        )

    if prepared_attempt is None:
        if clock() >= claim.expires_at:
            _record_blocked(
                batch_id,
                "proof_expired",
                expected_status=status,
                expected_version=state_version,
            )
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=None,
                worker_acknowledged=None,
                error_code="proof_expired",
            )
        invocation = _invoke_mode(
            claim=claim,
            expected_tables=expected_tables,
            config=worker_config,
            runner=runner,
            mode="prepare",
        )
        exit_code = invocation.exit_code
        check = invocation.check
        worker_ack = invocation.worker_acknowledged
        failure = invocation.failure
        if failure is not None or check is None:
            code = failure or "invalid_worker_result"
            _record_blocked(batch_id, code, expected_status=status, expected_version=state_version)
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code=code,
            )
        if check.outcome != "prepared" or check.prepared_attempt is None:
            code = check.error_code or "invalid_worker_result"
            _record_blocked(batch_id, code, expected_status=status, expected_version=state_version)
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code=code,
            )
        try:
            state = persist_batch_prepared_state(
                WAREHOUSE_QUEUE_STORE_ID,
                batch_id,
                prepared_attempt=check.prepared_attempt,
            )
        except Exception as error:
            code = _queue_error_code(error)
            _record_blocked(batch_id, code, expected_status=status, expected_version=state_version)
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code=code,
            )
        status = str(state.get("status") or "prepared")
        state_version = int(state.get("version", 0))
        prepared_attempt = state.get("prepared_attempt") if isinstance(state.get("prepared_attempt"), dict) else None
        if prepared_attempt is None:
            _record_blocked(batch_id, "recovery_missing", expected_status=status, expected_version=state_version)
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code="recovery_missing",
            )

    if prepared_attempt is None:
        _record_blocked(batch_id, "recovery_missing", expected_status=status, expected_version=state_version)
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code="recovery_missing",
        )

    if clock() >= claim.expires_at:
        _record_blocked(
            batch_id,
            "proof_expired",
            expected_status=status,
            expected_version=state_version,
        )
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code="proof_expired",
        )
    try:
        committing = record_batch_recovery_state(
            WAREHOUSE_QUEUE_STORE_ID,
            batch_id,
            status="committing",
            error_code=None,
            expected_status="prepared",
            expected_version=state_version,
        )
    except RecoveryStateConflict:
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code="state_conflict",
        )
    except Exception as error:
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=None,
            worker_acknowledged=None,
            error_code=_queue_error_code(error),
        )
    status = str(committing.get("status") or "committing")
    state_version = int(committing.get("version", 0))
    ambiguous_recovery = _ambiguous_recovery(claim, prepared_attempt)
    invocation = _invoke_mode(
        claim=claim,
        expected_tables=expected_tables,
        config=worker_config,
        runner=runner,
        mode="commit",
        prepared_attempt=prepared_attempt,
    )
    exit_code = invocation.exit_code
    check = invocation.check
    worker_ack = invocation.worker_acknowledged
    failure = invocation.failure
    if failure is not None or check is None:
        code = failure or "invalid_worker_result"
        _record_blocked(
            batch_id,
            code,
            recovery=ambiguous_recovery,
            expected_status=status,
            expected_version=state_version,
        )
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=exit_code,
            worker_acknowledged=worker_ack,
            error_code=code,
        )
    if check.outcome == "acknowledged":
        if clock() >= claim.expires_at:
            _record_blocked(
                batch_id,
                "proof_expired",
                expected_status=status,
                expected_version=state_version,
            )
            return WarehouseDeletionBatchOutcome(
                claimed=True,
                acknowledged=False,
                batch_id=batch_id,
                exit_code=exit_code,
                worker_acknowledged=worker_ack,
                error_code="proof_expired",
            )
        return _acknowledge_verified(claim, exit_code=exit_code or 0)
    if check.outcome == "recovery_required":
        code = check.error_code or "recovery_missing"
        _record_blocked(
            batch_id,
            code,
            recovery=check.recovery if check.recovery is not None else ambiguous_recovery,
            expected_status=status,
            expected_version=state_version,
        )
        return WarehouseDeletionBatchOutcome(
            claimed=True,
            acknowledged=False,
            batch_id=batch_id,
            exit_code=exit_code,
            worker_acknowledged=worker_ack,
            error_code=code,
        )
    code = check.error_code or "invalid_worker_result"
    _record_blocked(
        batch_id,
        code,
        recovery=ambiguous_recovery,
        expected_status=status,
        expected_version=state_version,
    )
    return WarehouseDeletionBatchOutcome(
        claimed=True,
        acknowledged=False,
        batch_id=batch_id,
        exit_code=exit_code,
        worker_acknowledged=worker_ack,
        error_code=code,
    )


class WarehouseDeletionBatchConfig(dagster.Config):
    batch_limit: int = pydantic.Field(default=10_000, gt=0)


@dagster.op
def run_warehouse_deletion_batch_op(context: dagster.OpExecutionContext, config: WarehouseDeletionBatchConfig) -> None:
    outcome = run_warehouse_deletion_batch(limit=config.batch_limit)
    context.add_output_metadata(
        {
            "claimed": dagster.MetadataValue.bool(outcome.claimed),
            "acknowledged": dagster.MetadataValue.bool(outcome.acknowledged),
            "error_code": dagster.MetadataValue.text(outcome.error_code or ""),
        }
    )
