import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from unittest.mock import Mock, patch

from posthog.dags import warehouse_deletion_adapter as adapter
from posthog.dags.warehouse_deletion_adapter import (
    WarehouseDeletionAdapterError,
    WarehouseDeletionWorkerConfig,
    build_warehouse_deletion_request,
    resolve_expected_table_generations,
    run_warehouse_deletion_batch,
    validate_warehouse_deletion_result,
)
from posthog.models.deferred_uuid_deletion import (
    CLICKHOUSE_QUEUE_STORE_ID,
    WAREHOUSE_QUEUE_STORE_ID,
    ClaimedBatch,
    ClaimedCutoff,
    ClaimedKey,
    DeferredUuidDeletionStoreAck,
    RecoveryStateConflict,
    acknowledge_batch,
    begin_operation,
    begin_producer_batch_selection,
    claim_batch,
    enqueue_producer_batch,
    ensure_batch_recovery_evidence,
    ensure_store,
    get_batch_recovery_state,
    persist_batch_prepared_state,
    record_batch_recovery_state,
    seal_operation,
    seal_producer_batch,
    verify_batch,
)

TEAM = 7
CUTOFF = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
EVENTS_UUID = "11111111-2222-3333-4444-555555555555"
TAILS_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EXPECTED_TABLES = [
    {"table": "events", "table_uuid": EVENTS_UUID},
    {"table": "events_tails", "table_uuid": TAILS_UUID},
]
ACK_SNAPSHOT = 11
PREPARED_ATTEMPT = {
    "has_work": True,
    "idempotency_key": "33333333-4444-4555-8666-777777777777",
    "commit_request": {"read_snapshot": 7, "uploads": ["s3://bucket/vector.puffin"]},
    "uploads": [{"path": "s3://bucket/vector.puffin", "size": 123}],
    "expected_tables": EXPECTED_TABLES,
}
NO_WORK_PREPARED_ATTEMPT = {
    "has_work": False,
    "expected_tables": EXPECTED_TABLES,
}
RECOVERY_STATE = {
    "idempotency_key": "33333333-4444-4555-8666-777777777777",
    "receipt": None,
    "uploads": ["s3://bucket/vector.puffin"],
}


def _make_warehouse_claim(*, expires_at: datetime | None = None):
    operation = begin_operation(team_id=TEAM, expected_batch_ids=["batch"], expires_at=expires_at)
    begin_producer_batch_selection(operation.operation_id, "batch")
    seal_producer_batch(operation.operation_id, "batch", [("shard", TEAM, uuid4())], CUTOFF)
    seal_operation(operation.operation_id)
    enqueue_producer_batch(operation.operation_id, "batch")
    ensure_store(WAREHOUSE_QUEUE_STORE_ID)
    claim = claim_batch(WAREHOUSE_QUEUE_STORE_ID, 10)
    assert claim is not None
    return operation, claim


def _valid_tables(request: dict, snapshot_id: int = ACK_SNAPSHOT) -> list[dict]:
    return [
        {
            "table": "events",
            "table_uuid": request["expected_tables"][0]["table_uuid"],
            "files_scanned": 2,
            "files_changed": 1,
            "deleted_rows": 3,
            "verified_snapshot_id": snapshot_id,
            "verified": True,
        },
        {
            "table": "events_tails",
            "table_uuid": request["expected_tables"][1]["table_uuid"],
            "files_scanned": 1,
            "files_changed": 1,
            "deleted_rows": 1,
            "verified_snapshot_id": snapshot_id,
            "verified": True,
        },
    ]


def _result(
    request: dict,
    *,
    mode: str | None = None,
    catalog: str | None = None,
    namespace: str | None = None,
    snapshot_id: int = 0,
    commit_snapshot_id: int = 0,
    acknowledged: bool = False,
    reconciliation_required: bool = False,
    replan_safe: bool = False,
    replan_reason: str | None = None,
    prepared_attempt: dict | None = None,
    recovery: dict | None = None,
    tables: list[dict] | None = None,
    error: dict | None = None,
    proof: dict | None = None,
) -> dict:
    return {
        "contract_version": 2,
        "mode": mode or request["mode"],
        "catalog": request["catalog"] if catalog is None else catalog,
        "namespace": request["namespace"] if namespace is None else namespace,
        "batch": request["batch"],
        "proof": request["proof"] if proof is None else proof,
        "expected_tables": request["expected_tables"],
        "snapshot_id": snapshot_id,
        "commit_snapshot_id": commit_snapshot_id,
        "acknowledged": acknowledged,
        "reconciliation_required": reconciliation_required,
        "replan_safe": replan_safe,
        "replan_reason": replan_reason,
        "prepared_attempt": prepared_attempt,
        "recovery": recovery,
        "tables": tables or [],
        "error": error,
    }


def _prepare_result(request: dict) -> dict:
    return _result(request, prepared_attempt=PREPARED_ATTEMPT)


def _ack_result(request: dict, *, snapshot_id: int = ACK_SNAPSHOT, commit_snapshot_id: int | None = None) -> dict:
    if commit_snapshot_id is None:
        commit_snapshot_id = snapshot_id
    return _result(
        request,
        snapshot_id=snapshot_id,
        commit_snapshot_id=commit_snapshot_id,
        acknowledged=True,
        tables=_valid_tables(request, snapshot_id),
    )


def _resolver(_config):
    return EXPECTED_TABLES


def _worker_config() -> WarehouseDeletionWorkerConfig:
    return WarehouseDeletionWorkerConfig(
        hoglake_url="https://hoglake.example.test", command=("worker",), environment={}
    )


def _sample_claim() -> ClaimedBatch:
    operation_id = uuid4()
    sealed_at = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    uuid_value = UUID("11111111-2222-3333-4444-555555555555")
    return ClaimedBatch(
        store_id="warehouse",
        batch_id=1,
        operation_id=operation_id,
        team_id=TEAM,
        sealed_at=sealed_at,
        expires_at=sealed_at + timedelta(days=1),
        keys=(ClaimedKey(operation_id=operation_id, original_batch_id="b", team_id=TEAM, uuid=uuid_value),),
        cutoffs=(ClaimedCutoff(team_id=TEAM, uuid=uuid_value, max_cutoff=sealed_at),),
    )


@pytest.mark.django_db
def test_build_warehouse_deletion_request_v2_modes_and_validation() -> None:
    _, claim = _make_warehouse_claim()
    prepare = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="prepare")
    assert prepare["contract_version"] == 2
    assert prepare["mode"] == "prepare"
    assert prepare["catalog"] == "posthog"
    assert prepare["namespace"] == "posthog"
    assert prepare["batch"] == {
        "store_id": "warehouse",
        "batch_id": claim.batch_id,
        "operation_id": str(claim.operation_id),
    }
    assert prepare["proof"]["sealed_at"] == adapter.format_rfc3339_utc(claim.sealed_at)
    assert prepare["proof"]["expires_at"] == adapter.format_rfc3339_utc(claim.expires_at)
    assert prepare["proof"]["selection_digest"] == claim.selection_digest
    assert prepare["selection"]["cutoffs"][0]["max_cutoff"] == "2026-01-02T03:04:05.123456Z"
    assert prepare["prepared_attempt"] is None
    assert prepare["recovery"] is None
    assert prepare["expected_tables"] == EXPECTED_TABLES

    commit = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="commit", prepared_attempt=PREPARED_ATTEMPT)
    assert commit["prepared_attempt"] == PREPARED_ATTEMPT
    assert commit["recovery"] is None
    recover = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="recover", recovery=RECOVERY_STATE)
    assert recover["recovery"] == RECOVERY_STATE
    assert recover["prepared_attempt"] is None
    with pytest.raises(WarehouseDeletionAdapterError) as error:
        build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="commit")
    assert error.value.code == "invalid_request"
    with pytest.raises(WarehouseDeletionAdapterError):
        build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="prepare", prepared_attempt=PREPARED_ATTEMPT)
    custom = build_warehouse_deletion_request(claim, EXPECTED_TABLES, catalog="warehouse", namespace="shared")
    assert custom["catalog"] == "warehouse"
    assert custom["namespace"] == "shared"


def test_build_warehouse_deletion_request_rejects_cutoff_after_seal_and_multiple_teams() -> None:
    operation_id = uuid4()
    sealed_at = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    late_uuid = UUID("11111111-2222-3333-4444-555555555555")
    late = ClaimedBatch(
        store_id="warehouse",
        batch_id=1,
        operation_id=operation_id,
        team_id=TEAM,
        sealed_at=sealed_at,
        expires_at=sealed_at + timedelta(days=1),
        keys=(ClaimedKey(operation_id=operation_id, original_batch_id="b", team_id=TEAM, uuid=late_uuid),),
        cutoffs=(ClaimedCutoff(team_id=TEAM, uuid=late_uuid, max_cutoff=sealed_at + timedelta(microseconds=1)),),
    )
    with pytest.raises(WarehouseDeletionAdapterError) as error:
        build_warehouse_deletion_request(late, EXPECTED_TABLES)
    assert error.value.code == "cutoff_after_seal"

    mixed = ClaimedBatch(
        store_id="warehouse",
        batch_id=1,
        operation_id=operation_id,
        team_id=TEAM,
        sealed_at=sealed_at,
        expires_at=sealed_at + timedelta(days=1),
        keys=(
            ClaimedKey(operation_id=operation_id, original_batch_id="b", team_id=TEAM, uuid=late_uuid),
            ClaimedKey(operation_id=operation_id, original_batch_id="b", team_id=TEAM + 1, uuid=late_uuid),
        ),
        cutoffs=(
            ClaimedCutoff(team_id=TEAM, uuid=late_uuid, max_cutoff=sealed_at),
            ClaimedCutoff(team_id=TEAM + 1, uuid=late_uuid, max_cutoff=sealed_at),
        ),
    )
    with pytest.raises(WarehouseDeletionAdapterError) as error:
        build_warehouse_deletion_request(mixed, EXPECTED_TABLES)
    assert error.value.code == "invalid_selection"


def test_expected_table_generations_use_shared_posthog_namespace_and_bearer_token() -> None:
    session = Mock()
    session.get.side_effect = [
        Mock(status_code=200, json=lambda: {"table_uuid": EVENTS_UUID}),
        Mock(status_code=200, json=lambda: {"table_uuid": TAILS_UUID}),
    ]
    config = WarehouseDeletionWorkerConfig(
        hoglake_url="https://hoglake.example.test", catalog="posthog", namespace="posthog", token="secret-token"
    )
    tables = resolve_expected_table_generations(config, session=session)
    assert tables == EXPECTED_TABLES
    assert session.get.call_count == 2
    assert session.get.call_args_list[0].args[0] == (
        "https://hoglake.example.test/v1/catalogs/posthog/namespaces/posthog/tables/events"
    )
    assert session.get.call_args_list[1].args[0] == (
        "https://hoglake.example.test/v1/catalogs/posthog/namespaces/posthog/tables/events_tails"
    )
    assert session.get.call_args_list[0].kwargs["params"] == {"totals": "false"}
    assert session.get.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer secret-token"


def test_worker_config_defaults_to_shared_posthog_namespace_and_env_token() -> None:
    config = WarehouseDeletionWorkerConfig.from_env(
        {
            "HOGLAKE_DELETION_URL": "https://hoglake.example.test",
            "HOGLAKE_DELETION_TOKEN": "token",
            "HOGLAKE_DELETION_S3_REGION": "us-east-1",
        }
    )
    assert config.namespace == "posthog"
    assert config.catalog == "posthog"
    assert config.token == "token"
    assert config.command == ("hoglake-deletion-worker",)


@pytest.mark.django_db
def test_two_phase_prepare_commit_acks_only_after_verified_result_and_closes() -> None:
    operation, claim = _make_warehouse_claim()
    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    clickhouse_claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, 10)
    assert clickhouse_claim is not None
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, clickhouse_claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, clickhouse_claim.batch_id)
    modes: list[str] = []
    persisted_at_commit: dict | None = None

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            assert request["prepared_attempt"] is None
            assert request["recovery"] is None
            return 0, json.dumps(_prepare_result(request))
        assert request["mode"] == "commit"
        nonlocal persisted_at_commit
        persisted_at_commit = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
        assert request["prepared_attempt"] == PREPARED_ATTEMPT
        assert request["recovery"] is None
        return 0, json.dumps(_ack_result(request))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch", wraps=adapter.verify_batch) as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch", wraps=adapter.acknowledge_batch) as ack,
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare", "commit"]
    assert persisted_at_commit is not None
    assert persisted_at_commit["status"] == "committing"
    assert persisted_at_commit["prepared_attempt"] == PREPARED_ATTEMPT
    assert outcome.claimed is True
    assert outcome.acknowledged is True
    assert outcome.exit_code == 0
    assert outcome.worker_acknowledged is True
    assert outcome.error_code is None
    verify.assert_called_once_with(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    ack.assert_called_once_with(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert (
        DeferredUuidDeletionStoreAck.objects.unscoped()
        .filter(store_id=WAREHOUSE_QUEUE_STORE_ID, operation=operation)
        .exists()
    )
    operation.refresh_from_db()
    assert operation.state == "closed"
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "acknowledged"
    assert state["prepared_attempt"] == PREPARED_ATTEMPT


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error_code",
    [
        "invalid_mode",
        "target_mismatch",
        "prepared_attempt_missing",
        "invalid_prepared_attempt",
        "invalid_recovery",
        "recovery_missing",
        "recovery_mismatch",
        "late_rows_follow_up_required",
        "selection_mismatch",
        "proof_expired",
        "partial_outcome",
        "table_generation_mismatch",
    ],
)
def test_worker_rejection_returns_exit_zero_and_error_without_acknowledging(error_code: str) -> None:
    _make_warehouse_claim()
    calls: list[str] = []

    def runner(request, config):
        calls.append(request["mode"])
        return 0, json.dumps(_result(request, error={"code": error_code, "message": "static failure"}))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert calls == ["prepare"]
    assert outcome.exit_code == 0
    assert outcome.worker_acknowledged is False
    assert outcome.error_code == error_code
    assert outcome.acknowledged is False
    verify.assert_not_called()
    ack.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error_code",
    [
        "invalid_mode",
        "target_mismatch",
        "prepared_attempt_missing",
        "invalid_prepared_attempt",
        "invalid_recovery",
        "recovery_missing",
        "recovery_mismatch",
        "late_rows_follow_up_required",
        "selection_mismatch",
        "proof_expired",
        "partial_outcome",
        "table_generation_mismatch",
    ],
)
def test_commit_rejection_returns_exit_zero_and_error_without_acknowledging(error_code: str) -> None:
    _make_warehouse_claim()
    modes: list[str] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        return 0, json.dumps(_result(request, error={"code": error_code, "message": "static failure"}))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare", "commit"]
    assert outcome.exit_code == 0
    assert outcome.worker_acknowledged is False
    assert outcome.error_code == error_code
    assert outcome.acknowledged is False
    verify.assert_not_called()
    ack.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case,expected_code",
    [
        ("proof", "proof_mismatch"),
        ("partial", "partial_outcome"),
        ("generation", "table_generation_mismatch"),
        ("target", "target_mismatch"),
        ("extra_field", "invalid_worker_result"),
    ],
)
def test_adapter_rejects_mismatched_echo_partial_or_generation_changed_success_result(
    case: str, expected_code: str
) -> None:
    _make_warehouse_claim()

    def runner(request, config):
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        tables = _valid_tables(request)
        result = _result(
            request,
            snapshot_id=ACK_SNAPSHOT,
            commit_snapshot_id=ACK_SNAPSHOT,
            acknowledged=True,
            tables=tables,
        )
        if case == "proof":
            result["proof"] = {**result["proof"], "selection_digest": "sha256:" + "0" * 64}
        elif case == "partial":
            result["tables"] = tables[:1]
        elif case == "generation":
            result["tables"][0]["table_uuid"] = "00000000-0000-4000-8000-000000000001"
        elif case == "target":
            result["catalog"] = "other"
        elif case == "extra_field":
            result["unexpected"] = True
        return 0, json.dumps(result)

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert outcome.exit_code == 0
    assert outcome.acknowledged is False
    assert outcome.error_code == expected_code
    verify.assert_not_called()
    ack.assert_not_called()


@pytest.mark.django_db
def test_adapter_does_not_invoke_worker_after_proof_expires() -> None:
    operation, claim = _make_warehouse_claim()
    runner = Mock()
    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(),
            expected_tables_resolver=_resolver,
            worker_runner=runner,
            now=lambda: claim.expires_at + timedelta(seconds=1),
        )
    assert outcome.exit_code is None
    assert outcome.acknowledged is False
    assert outcome.error_code == "proof_expired"
    runner.assert_not_called()
    verify.assert_not_called()
    ack.assert_not_called()
    assert operation.state == "open"


@pytest.mark.django_db
def test_commit_ambiguous_persists_recovery_and_recover_mode_completes_exactly() -> None:
    operation, claim = _make_warehouse_claim()
    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    clickhouse_claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, 10)
    assert clickhouse_claim is not None
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, clickhouse_claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, clickhouse_claim.batch_id)
    modes: list[str] = []
    recovery_seen: list[dict] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        if request["mode"] == "commit":
            return 0, json.dumps(
                _result(
                    request,
                    reconciliation_required=True,
                    recovery=RECOVERY_STATE,
                    error={"code": "commit_ambiguous", "message": "commit outcome is ambiguous"},
                )
            )
        assert request["mode"] == "recover"
        recovery_seen.append(request["recovery"])
        return 0, json.dumps(_ack_result(request))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        first = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare", "commit"]
    assert first.exit_code == 0
    assert first.worker_acknowledged is False
    assert first.error_code == "commit_ambiguous"
    assert first.acknowledged is False
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["prepared_attempt"] == PREPARED_ATTEMPT
    assert state["recovery"] == RECOVERY_STATE
    assert claim_batch(WAREHOUSE_QUEUE_STORE_ID, 10).batch_id == claim.batch_id

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch", wraps=adapter.verify_batch) as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch", wraps=adapter.acknowledge_batch) as ack,
    ):
        second = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare", "commit", "recover"]
    assert recovery_seen == [RECOVERY_STATE]
    assert second.exit_code == 0
    assert second.acknowledged is True
    assert second.error_code is None
    verify.assert_called_once_with(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    ack.assert_called_once_with(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    operation.refresh_from_db()
    assert operation.state == "closed"


@pytest.mark.django_db
def test_recover_ambiguity_updates_recovery_and_missing_recovery_blocks_without_fresh_apply() -> None:
    operation, claim = _make_warehouse_claim()
    updated_recovery = {**RECOVERY_STATE, "receipt": {"snapshot_id": 9}}
    modes: list[str] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        if request["mode"] == "commit":
            return 0, json.dumps(
                _result(
                    request,
                    reconciliation_required=True,
                    recovery=RECOVERY_STATE,
                    error={"code": "survivor_mismatch", "message": "survivor verification failed"},
                )
            )
        return 0, json.dumps(
            _result(
                request,
                reconciliation_required=True,
                recovery=updated_recovery,
                error={"code": "survivor_mismatch", "message": "survivor verification failed"},
            )
        )

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        first = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
        second = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert first.error_code == "survivor_mismatch"
    assert second.error_code == "survivor_mismatch"
    assert modes == ["prepare", "commit", "recover"]
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["recovery"] == updated_recovery
    assert state["prepared_attempt"] == PREPARED_ATTEMPT

    assert operation.state == "open"


@pytest.mark.django_db
def test_commit_reconciliation_without_recovery_state_constructs_envelope_and_recovers() -> None:
    _, claim = _make_warehouse_claim()
    modes: list[str] = []
    recoveries: list[dict] = []
    expected_recovery = {
        "kind": "ambiguous_commit",
        "revision_id": claim.selection_digest,
        "prepared_attempt": PREPARED_ATTEMPT,
    }

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        if request["mode"] == "recover":
            recoveries.append(request["recovery"])
        return 0, json.dumps(
            _result(
                request,
                reconciliation_required=True,
                recovery=None,
                error={"code": "recovery_missing", "message": "recovery state is missing"},
            )
        )

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        missing = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
        blocked = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert missing.error_code == "recovery_missing"
    assert blocked.error_code == "recovery_missing"
    assert modes == ["prepare", "commit", "recover"]
    assert recoveries == [expected_recovery]
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["recovery"] == expected_recovery
    assert state["prepared_attempt"] == PREPARED_ATTEMPT


@pytest.mark.django_db
def test_committing_write_failure_prevents_commit_and_allows_prepared_retry() -> None:
    _, claim = _make_warehouse_claim()
    modes: list[str] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        return 0, json.dumps(_ack_result(request))

    with patch(
        "posthog.dags.warehouse_deletion_adapter.record_batch_recovery_state",
        side_effect=RuntimeError("database unavailable"),
    ):
        first = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare"]
    assert first.claimed is True
    assert first.acknowledged is False
    assert first.error_code == "queue_error"
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "prepared"
    assert state["prepared_attempt"] == PREPARED_ATTEMPT

    second = run_warehouse_deletion_batch(
        config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
    )
    assert modes == ["prepare", "commit"]
    assert second.acknowledged is True
    assert second.error_code is None


@pytest.mark.django_db
def test_committing_transition_conflict_prevents_commit_and_keeps_prepared_state() -> None:
    _, claim = _make_warehouse_claim()
    modes: list[str] = []

    def runner(request, config):
        modes.append(request["mode"])
        return 0, json.dumps(_prepare_result(request))

    with patch(
        "posthog.dags.warehouse_deletion_adapter.record_batch_recovery_state",
        side_effect=RecoveryStateConflict("another worker already owns commit"),
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare"]
    assert outcome.acknowledged is False
    assert outcome.error_code == "state_conflict"
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "prepared"
    assert state["prepared_attempt"] == PREPARED_ATTEMPT


@pytest.mark.django_db
def test_no_work_commit_acknowledges_with_read_snapshot_and_zero_commit_snapshot() -> None:
    operation, claim = _make_warehouse_claim()
    ensure_store(CLICKHOUSE_QUEUE_STORE_ID)
    clickhouse_claim = claim_batch(CLICKHOUSE_QUEUE_STORE_ID, 10)
    assert clickhouse_claim is not None
    verify_batch(CLICKHOUSE_QUEUE_STORE_ID, clickhouse_claim.batch_id)
    acknowledge_batch(CLICKHOUSE_QUEUE_STORE_ID, clickhouse_claim.batch_id)
    modes: list[str] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_result(request, prepared_attempt=NO_WORK_PREPARED_ATTEMPT))
        return 0, json.dumps(_ack_result(request, snapshot_id=6, commit_snapshot_id=0))

    outcome = run_warehouse_deletion_batch(
        config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
    )
    assert modes == ["prepare", "commit"]
    assert outcome.acknowledged is True
    assert outcome.error_code is None
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "acknowledged"
    assert state["prepared_attempt"] == NO_WORK_PREPARED_ATTEMPT
    operation.refresh_from_db()
    assert operation.state == "closed"


@pytest.mark.django_db
def test_committing_status_with_only_prepared_attempt_recovers_ambiguous_commit() -> None:
    _, claim = _make_warehouse_claim()
    ensure_batch_recovery_evidence(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        expected_tables=EXPECTED_TABLES,
        selection_digest=claim.selection_digest,
    )
    prepared_state = persist_batch_prepared_state(
        WAREHOUSE_QUEUE_STORE_ID, claim.batch_id, prepared_attempt=PREPARED_ATTEMPT
    )
    record_batch_recovery_state(
        WAREHOUSE_QUEUE_STORE_ID,
        claim.batch_id,
        status="committing",
        error_code=None,
        expected_status="prepared",
        expected_version=int(prepared_state["version"]),
    )
    requests: list[dict] = []

    def runner(request, config):
        requests.append(request)
        return 0, json.dumps(_ack_result(request))

    outcome = run_warehouse_deletion_batch(
        config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
    )
    expected_recovery = {
        "kind": "ambiguous_commit",
        "revision_id": claim.selection_digest,
        "prepared_attempt": PREPARED_ATTEMPT,
    }
    assert [request["mode"] for request in requests] == ["recover"]
    assert requests[0]["recovery"] == expected_recovery
    assert requests[0]["prepared_attempt"] is None
    assert outcome.claimed is True
    assert outcome.acknowledged is True
    assert outcome.error_code is None
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "acknowledged"
    assert state["prepared_attempt"] == PREPARED_ATTEMPT
    assert state["recovery"] == expected_recovery


@pytest.mark.django_db
def test_commit_rejection_without_recovery_persists_envelope_and_recovers_next() -> None:
    _, claim = _make_warehouse_claim()
    modes: list[str] = []
    recoveries: list[dict] = []
    expected_recovery = {
        "kind": "ambiguous_commit",
        "revision_id": claim.selection_digest,
        "prepared_attempt": PREPARED_ATTEMPT,
    }

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        if request["mode"] == "commit":
            return 0, json.dumps(_result(request, error={"code": "proof_expired", "message": "expired"}))
        recoveries.append(request["recovery"])
        return 0, json.dumps(_ack_result(request))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        first = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare", "commit"]
    assert first.error_code == "proof_expired"
    assert first.acknowledged is False
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["recovery"] == expected_recovery

    second = run_warehouse_deletion_batch(
        config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
    )
    assert modes == ["prepare", "commit", "recover"]
    assert recoveries == [expected_recovery]
    assert second.acknowledged is True
    assert second.error_code is None


@pytest.mark.django_db
def test_late_rows_follow_up_persists_exact_recovery_and_recovers() -> None:
    _, claim = _make_warehouse_claim()
    late_recovery = {
        "kind": "late_rows_follow_up",
        "revision_id": claim.selection_digest,
        "prepared_attempt": PREPARED_ATTEMPT,
        "late_files": [{"path": "s3://bucket/late.parquet"}],
    }
    modes: list[str] = []
    recoveries: list[dict] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        if request["mode"] == "commit":
            return 0, json.dumps(
                _result(
                    request,
                    reconciliation_required=True,
                    recovery=late_recovery,
                    error={"code": "late_rows_follow_up_required", "message": "late rows require follow-up"},
                )
            )
        recoveries.append(request["recovery"])
        return 0, json.dumps(_ack_result(request))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        first = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert first.error_code == "late_rows_follow_up_required"
    assert first.error_code != "survivor_mismatch"
    assert first.acknowledged is False
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["error_code"] == "late_rows_follow_up_required"
    assert state["recovery"] == late_recovery

    second = run_warehouse_deletion_batch(
        config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
    )
    assert modes == ["prepare", "commit", "recover"]
    assert recoveries == [late_recovery]
    assert second.acknowledged is True
    assert second.error_code is None


@pytest.mark.django_db
def test_proof_expiry_after_commit_with_recovery_persists_recovery_state() -> None:
    operation, claim = _make_warehouse_claim()

    def runner(request, config):
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        return 0, json.dumps(
            _result(
                request,
                reconciliation_required=True,
                recovery=RECOVERY_STATE,
                error={"code": "proof_expired", "message": "selection proof has expired"},
            )
        )

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        outcome = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert outcome.exit_code == 0
    assert outcome.worker_acknowledged is False
    assert outcome.acknowledged is False
    assert outcome.error_code == "proof_expired"
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["error_code"] == "proof_expired"
    assert state["prepared_attempt"] == PREPARED_ATTEMPT
    assert state["recovery"] == RECOVERY_STATE
    operation.refresh_from_db()
    assert operation.state == "open"


@pytest.mark.django_db
@pytest.mark.parametrize("error_code", ["recovery_mismatch", "invalid_recovery"])
def test_recover_validation_error_keeps_saved_recovery_and_blocks(error_code: str) -> None:
    _, claim = _make_warehouse_claim()
    modes: list[str] = []

    def runner(request, config):
        modes.append(request["mode"])
        if request["mode"] == "prepare":
            return 0, json.dumps(_prepare_result(request))
        if request["mode"] == "commit":
            return 0, json.dumps(
                _result(
                    request,
                    reconciliation_required=True,
                    recovery=RECOVERY_STATE,
                    error={"code": "commit_ambiguous", "message": "commit outcome is ambiguous"},
                )
            )
        return 0, json.dumps(_result(request, error={"code": error_code, "message": "static failure"}))

    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        first = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
        second = run_warehouse_deletion_batch(
            config=_worker_config(), expected_tables_resolver=_resolver, worker_runner=runner
        )
    assert modes == ["prepare", "commit", "recover"]
    assert first.error_code == "commit_ambiguous"
    assert second.worker_acknowledged is False
    assert second.acknowledged is False
    assert second.error_code == error_code
    verify.assert_not_called()
    ack.assert_not_called()
    state = get_batch_recovery_state(WAREHOUSE_QUEUE_STORE_ID, claim.batch_id)
    assert state is not None
    assert state["status"] == "recovery_required"
    assert state["error_code"] == error_code
    assert state["prepared_attempt"] == PREPARED_ATTEMPT
    assert state["recovery"] == RECOVERY_STATE


@pytest.mark.django_db
def test_changed_table_generation_on_restart_is_refused_before_any_worker_call() -> None:
    _make_warehouse_claim()
    outcome = run_warehouse_deletion_batch(
        config=_worker_config(),
        expected_tables_resolver=_resolver,
        worker_runner=lambda request, config: (
            (0, json.dumps(_prepare_result(request)))
            if request["mode"] == "prepare"
            else (0, json.dumps(_result(request, error={"code": "proof_expired", "message": "expired"})))
        ),
    )
    assert outcome.error_code == "proof_expired"

    changed_tables = [
        {"table": "events", "table_uuid": "00000000-0000-4000-8000-000000000001"},
        {"table": "events_tails", "table_uuid": TAILS_UUID},
    ]
    runner = Mock()
    with (
        patch("posthog.dags.warehouse_deletion_adapter.verify_batch") as verify,
        patch("posthog.dags.warehouse_deletion_adapter.acknowledge_batch") as ack,
    ):
        changed = run_warehouse_deletion_batch(
            config=_worker_config(),
            expected_tables_resolver=lambda config: changed_tables,
            worker_runner=runner,
        )
    assert changed.error_code == "table_generation_mismatch"
    runner.assert_not_called()
    verify.assert_not_called()
    ack.assert_not_called()


def test_validate_warehouse_deletion_result_accepts_prepare_commit_and_recover_shapes() -> None:
    claim = _sample_claim()
    prepare = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="prepare")
    checked = validate_warehouse_deletion_result(prepare, _prepare_result(prepare))
    assert checked.outcome == "prepared"
    assert checked.prepared_attempt == PREPARED_ATTEMPT
    commit = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="commit", prepared_attempt=PREPARED_ATTEMPT)
    assert validate_warehouse_deletion_result(commit, _ack_result(commit)).outcome == "acknowledged"
    recover = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="recover", recovery=RECOVERY_STATE)
    recovery_check = validate_warehouse_deletion_result(
        recover,
        _result(
            recover,
            reconciliation_required=True,
            recovery=RECOVERY_STATE,
            error={"code": "commit_ambiguous", "message": "commit outcome is ambiguous"},
        ),
    )
    assert recovery_check.outcome == "recovery_required"
    assert recovery_check.recovery == RECOVERY_STATE


def test_validate_warehouse_deletion_result_enforces_snapshot_truthfulness() -> None:
    claim = _sample_claim()
    prepare = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="prepare")
    bad_prepare = _prepare_result(prepare)
    bad_prepare["snapshot_id"] = 1
    assert validate_warehouse_deletion_result(prepare, bad_prepare).error_code == "invalid_worker_result"

    commit = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="commit", prepared_attempt=PREPARED_ATTEMPT)
    missing_snapshot = _ack_result(commit)
    missing_snapshot.pop("snapshot_id")
    assert validate_warehouse_deletion_result(commit, missing_snapshot).error_code == "invalid_worker_result"

    missing_commit_snapshot = _ack_result(commit)
    missing_commit_snapshot.pop("commit_snapshot_id")
    assert validate_warehouse_deletion_result(commit, missing_commit_snapshot).error_code == "invalid_worker_result"

    table_snapshot_mismatch = _ack_result(commit)
    table_snapshot_mismatch["tables"][0]["verified_snapshot_id"] = ACK_SNAPSHOT + 1
    assert validate_warehouse_deletion_result(commit, table_snapshot_mismatch).error_code == "unverified_table"

    top_level_snapshot_mismatch = _ack_result(commit)
    top_level_snapshot_mismatch["snapshot_id"] = ACK_SNAPSHOT + 1
    top_level_snapshot_mismatch["commit_snapshot_id"] = ACK_SNAPSHOT + 1
    assert validate_warehouse_deletion_result(commit, top_level_snapshot_mismatch).error_code == "unverified_table"

    commit_snapshot_mismatch = _ack_result(commit, commit_snapshot_id=ACK_SNAPSHOT - 1)
    assert validate_warehouse_deletion_result(commit, commit_snapshot_mismatch).error_code == "invalid_worker_result"

    no_work_commit = build_warehouse_deletion_request(
        claim, EXPECTED_TABLES, mode="commit", prepared_attempt=NO_WORK_PREPARED_ATTEMPT
    )
    no_work_ack = _ack_result(no_work_commit, snapshot_id=6, commit_snapshot_id=0)
    assert validate_warehouse_deletion_result(no_work_commit, no_work_ack).outcome == "acknowledged"
    bad_no_work_ack = _ack_result(no_work_commit, snapshot_id=6, commit_snapshot_id=6)
    assert validate_warehouse_deletion_result(no_work_commit, bad_no_work_ack).error_code == "invalid_worker_result"

    recovery_with_work = {**RECOVERY_STATE, "prepared_attempt": PREPARED_ATTEMPT}
    recover = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="recover", recovery=recovery_with_work)
    late_ack = _ack_result(recover, snapshot_id=14, commit_snapshot_id=13)
    assert validate_warehouse_deletion_result(recover, late_ack).outcome == "acknowledged"
    bad_late_ack = _ack_result(recover, snapshot_id=14, commit_snapshot_id=15)
    assert validate_warehouse_deletion_result(recover, bad_late_ack).error_code == "invalid_worker_result"

    recovery_without_work = {**RECOVERY_STATE, "prepared_attempt": NO_WORK_PREPARED_ATTEMPT}
    recover_no_work = build_warehouse_deletion_request(
        claim, EXPECTED_TABLES, mode="recover", recovery=recovery_without_work
    )
    no_work_recover_ack = _ack_result(recover_no_work, snapshot_id=6, commit_snapshot_id=0)
    assert validate_warehouse_deletion_result(recover_no_work, no_work_recover_ack).outcome == "acknowledged"


def test_validate_warehouse_deletion_result_accepts_unmodified_worker_wire_output() -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures" / "warehouse_deletion_worker_wire.json").read_text())
    expected_keys = {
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
    }
    for case_name, cases in fixture.items():
        for mode, pair in cases.items():
            result = pair["result"]
            assert set(result) == expected_keys, (case_name, mode)
            assert result["replan_safe"] is False and result["replan_reason"] is None
            check = validate_warehouse_deletion_result(pair["request"], result)
            expected_outcome = "prepared" if mode == "prepare" else "acknowledged"
            assert check.outcome == expected_outcome, (case_name, mode, check)

            for field in ("replan_safe", "replan_reason"):
                missing = {key: value for key, value in result.items() if key != field}
                assert (
                    validate_warehouse_deletion_result(pair["request"], missing).error_code == "invalid_worker_result"
                ), (case_name, mode, field)


def test_validate_warehouse_deletion_result_validates_replan_fields_on_every_response() -> None:
    claim = _sample_claim()
    prepare = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="prepare")
    commit = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="commit", prepared_attempt=PREPARED_ATTEMPT)
    recover = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="recover", recovery=RECOVERY_STATE)
    responses = [
        (prepare, _prepare_result(prepare)),
        (commit, _ack_result(commit)),
        (recover, _result(recover, error={"code": "proof_expired", "message": "expired"})),
    ]
    for request, response in responses:
        for replan_safe, replan_reason in (
            (None, None),
            (0, None),
            ("false", None),
            (False, "stale_no_work"),
            (True, None),
            (True, "unknown"),
            (False, 1),
        ):
            mutated = {**response, "replan_safe": replan_safe, "replan_reason": replan_reason}
            assert validate_warehouse_deletion_result(request, mutated).error_code == "invalid_worker_result", (
                request["mode"],
                replan_safe,
                replan_reason,
            )


def test_validate_warehouse_deletion_result_enforces_replan_truthfulness() -> None:
    claim = _sample_claim()
    prepare = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="prepare")
    commit = build_warehouse_deletion_request(claim, EXPECTED_TABLES, mode="commit", prepared_attempt=PREPARED_ATTEMPT)
    no_work_commit = build_warehouse_deletion_request(
        claim, EXPECTED_TABLES, mode="commit", prepared_attempt=NO_WORK_PREPARED_ATTEMPT
    )
    recover_work = build_warehouse_deletion_request(
        claim, EXPECTED_TABLES, mode="recover", recovery={**RECOVERY_STATE, "prepared_attempt": PREPARED_ATTEMPT}
    )
    recover_no_work = build_warehouse_deletion_request(
        claim,
        EXPECTED_TABLES,
        mode="recover",
        recovery={**RECOVERY_STATE, "prepared_attempt": NO_WORK_PREPARED_ATTEMPT},
    )
    stale_error = {"code": "stale_conflict", "message": "stale commit conflicts exhausted retries"}

    first_commit = validate_warehouse_deletion_result(
        commit,
        _result(
            commit,
            snapshot_id=7,
            commit_snapshot_id=0,
            replan_safe=True,
            replan_reason="stale_first_commit",
            error=stale_error,
        ),
    )
    assert first_commit.outcome == "rejected"
    assert first_commit.replan_safe is True
    assert first_commit.replan_reason == "stale_first_commit"

    conflicting_replan = _result(
        commit,
        snapshot_id=7,
        commit_snapshot_id=0,
        reconciliation_required=True,
        recovery=RECOVERY_STATE,
        replan_safe=True,
        replan_reason="stale_first_commit",
        error=stale_error,
    )
    assert validate_warehouse_deletion_result(commit, conflicting_replan).error_code == "invalid_worker_result"

    first_commit_on_no_work = _result(
        no_work_commit,
        snapshot_id=7,
        commit_snapshot_id=0,
        replan_safe=True,
        replan_reason="stale_first_commit",
        error=stale_error,
    )
    assert (
        validate_warehouse_deletion_result(no_work_commit, first_commit_on_no_work).error_code
        == "invalid_worker_result"
    )

    no_work_on_work = _result(
        commit,
        snapshot_id=7,
        commit_snapshot_id=0,
        replan_safe=True,
        replan_reason="stale_no_work",
        error=stale_error,
    )
    assert validate_warehouse_deletion_result(commit, no_work_on_work).error_code == "invalid_worker_result"

    no_work_commit_ok = validate_warehouse_deletion_result(
        no_work_commit,
        _result(
            no_work_commit,
            snapshot_id=6,
            commit_snapshot_id=0,
            replan_safe=True,
            replan_reason="stale_no_work",
            error=stale_error,
        ),
    )
    assert no_work_commit_ok.outcome == "rejected"
    assert no_work_commit_ok.replan_safe is True

    recover_no_work_ok = validate_warehouse_deletion_result(
        recover_no_work,
        _result(
            recover_no_work,
            snapshot_id=6,
            commit_snapshot_id=0,
            replan_safe=True,
            replan_reason="stale_no_work",
            error=stale_error,
        ),
    )
    assert recover_no_work_ok.outcome == "rejected"
    assert recover_no_work_ok.replan_safe is True

    recover_work_not_safe = _result(
        recover_work,
        snapshot_id=6,
        commit_snapshot_id=0,
        replan_safe=True,
        replan_reason="stale_no_work",
        error=stale_error,
    )
    assert validate_warehouse_deletion_result(recover_work, recover_work_not_safe).error_code == "invalid_worker_result"

    prepare_replan = _result(prepare, replan_safe=True, replan_reason="stale_no_work", error=stale_error)
    assert validate_warehouse_deletion_result(prepare, prepare_replan).error_code == "invalid_worker_result"
