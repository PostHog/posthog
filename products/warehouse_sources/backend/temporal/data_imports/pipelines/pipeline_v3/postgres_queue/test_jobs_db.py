import re
import json
import time
import asyncio
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any, NamedTuple
from uuid import uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings

import psycopg
import redis.exceptions

from posthog.redis import get_client

from products.warehouse_sources.backend.temporal.data_imports.metrics import LOCK_TAKEOVER_LATEST_ERROR
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    ExportSignalMessage,
    ReplaceScopeRef,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer import (
    BatchConsumer,
    ConsumerConfig,
    DeltaBatchConsumerAdapter,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer import (
    PostgresProducer,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import BatchWriteResult
from products.warehouse_sources_queue.backend.core import batch_stream
from products.warehouse_sources_queue.backend.core.batch_stream import BatchStreamPublisher
from products.warehouse_sources_queue.backend.core.jobs_db import (
    _SYNC_POOLS,
    BATCH_TABLE,
    CLAIM_ELIGIBILITY_INTERVAL,
    LEASE_TABLE,
    LOADED_PREFIX_CURSOR_KEY,
    PARTITION_PRUNING_INTERVAL,
    STATUS_TABLE,
    TAKEOVER_STALE_THRESHOLD_SECONDS,
    BatchQueue,
    ClaimCursor,
    ExecutingAttempt,
    InterruptionHistory,
    LoadedPrefix,
    PendingBatch,
    QueueDepth,
    _claim_window_sql,
    _claimable_count_sql,
    _orphaned_candidate_runs_sql,
    _queue_depth_sql,
    _queue_freshness_sql,
    _state_claim_candidates_sql,
    _sync_connection_pool,
    build_status_dual_write_sql,
    queue_gauges_slot_key,
    sync_type_scope_sql,
)
from products.warehouse_sources_queue.backend.testing import (
    BATCH_DEFAULTS as _BATCH_DEFAULTS,
    ensure_queue_tables as _ensure_tables,
    get_test_database_url as _get_test_database_url,
    truncate_queue_tables as _truncate_tables,
)

# Distinct per-pod identities for the group-lease tests.
_JOBS_DB = "products.warehouse_sources_queue.backend.core.jobs_db"
OWNER_A = str(uuid4())
OWNER_B = str(uuid4())


async def _claim(conn: psycopg.AsyncConnection[Any], owner: str = OWNER_A, **kwargs: Any) -> list[PendingBatch]:
    return await BatchQueue.get_unprocessed_and_lock(conn, owner_token=owner, **kwargs)


async def _release(conn: psycopg.AsyncConnection[Any], *, batches: list[PendingBatch], owner: str = OWNER_A) -> None:
    await BatchQueue.unlock_for_batches(conn, batches=batches, owner_token=owner)


async def _insert_batch(conn: psycopg.AsyncConnection[Any], **overrides: Any) -> str:
    params = {**_BATCH_DEFAULTS, **overrides}
    return await BatchQueue.insert(conn, **params)


async def _seed_gate_probe_population(conn: psycopg.AsyncConnection[Any]) -> None:
    # Seed each probe's population and analyze, so the index pins are
    # deterministic. With one row the planner rates the partial indexes that
    # cover each probe on empty statistics, and the failed-run probe can pick
    # sb_failed_changed_idx instead. Failed batches spread across many runs is
    # the shape sb_run_gate_idx exists for, and executing batches spread across
    # many groups is the shape sb_schema_busy_idx exists for. Keep the
    # claimable set small: with many claimable runs the planner hashes every
    # failed batch once, which is a correct plan for that shape.
    await conn.execute(f"""
        INSERT INTO {BATCH_TABLE} (
            team_id, schema_id, source_id, job_id, run_uuid, batch_index,
            s3_path, row_count, byte_size, is_final_batch, sync_type,
            resource_name, latest_state, state_changed_at
        )
        SELECT 1, 'seed-schema-' || (g % 200), 'source-1', 'job-1', 'seed-run-' || (g % 500), g,
               's3://bucket/path', 100, 1024, false, 'full_refresh', 'test_resource',
               CASE WHEN g <= 2500 THEN 'failed' ELSE 'executing' END,
               now() - (g || ' seconds')::interval
        FROM generate_series(1, 3000) g
    """)
    for n in range(3):
        await _insert_batch(conn, schema_id=f"schema-{n}", run_uuid=f"run-{n}")
    await conn.execute(f"ANALYZE {BATCH_TABLE}")


@pytest.fixture(scope="session")
def _db_url() -> str:
    return _get_test_database_url()


@pytest.fixture(scope="session", autouse=True)
def _create_tables(_db_url: str) -> None:
    with psycopg.Connection.connect(_db_url, autocommit=True) as conn:
        _ensure_tables(conn)


@pytest.fixture(autouse=True)
def _clean_tables(_db_url: str) -> None:
    with psycopg.Connection.connect(_db_url, autocommit=True) as conn:
        _truncate_tables(conn)
        conn.execute("SELECT pg_advisory_unlock_all()")


@pytest.fixture
async def conn(_db_url: str):
    async with await psycopg.AsyncConnection.connect(_db_url, autocommit=True) as c:
        yield c


@pytest.fixture
async def conn_b(_db_url: str):
    async with await psycopg.AsyncConnection.connect(_db_url, autocommit=True) as c:
        yield c


@pytest.fixture
def sync_conn(_db_url: str):
    with psycopg.Connection.connect(_db_url, autocommit=True) as c:
        yield c


@pytest.mark.django_db(transaction=True)
class TestReconcileSweepSlot:
    @pytest.mark.asyncio
    async def test_first_acquire_wins_and_slot_is_not_reentrant(self, conn, conn_b):
        assert await BatchQueue.try_acquire_reconcile_sweep_slot(conn, owner_token="pod-a") is True
        assert await BatchQueue.try_acquire_reconcile_sweep_slot(conn_b, owner_token="pod-b") is False
        # Same owner is refused too: the slot paces the fleet-wide cadence, it
        # is not an ownership lock — re-entrancy would let one pod sweep in a
        # tight loop, which is exactly the stampede the slot exists to prevent.
        assert await BatchQueue.try_acquire_reconcile_sweep_slot(conn, owner_token="pod-a") is False

    @pytest.mark.asyncio
    async def test_expired_slot_is_reacquirable(self, conn, conn_b):
        assert await BatchQueue.try_acquire_reconcile_sweep_slot(conn, owner_token="pod-a", ttl_seconds=0) is True
        assert await BatchQueue.try_acquire_reconcile_sweep_slot(conn_b, owner_token="pod-b") is True


@pytest.mark.parametrize(
    "sync_types,exclude_sync_types,expected",
    [
        (None, None, "__queue-gauges__"),
        (["cdc"], None, "__queue-gauges__:only:cdc"),
        (None, ["cdc"], "__queue-gauges__:except:cdc"),
        (["webhook", "cdc"], None, "__queue-gauges__:only:cdc,webhook"),
    ],
)
def test_slot_key_is_per_fleet_partition(sync_types, exclude_sync_types, expected):
    assert queue_gauges_slot_key(sync_types=sync_types, exclude_sync_types=exclude_sync_types) == expected


@pytest.mark.django_db(transaction=True)
class TestQueueGaugesSlot:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_ttl,second_owner,second_key,expected",
        [
            # The holder renews its own live slot, or no pod samples until the TTL runs out.
            (240, "pod-a", None, True),
            (240, "pod-b", None, False),
            (0, "pod-b", None, True),
            # Each fleet elects its own sampler, so every fleet keeps exporting the gauges.
            (240, "pod-b", "__queue-gauges__:only:cdc", True),
        ],
    )
    async def test_slot_election(self, conn, conn_b, first_ttl, second_owner, second_key, expected):
        default_key = queue_gauges_slot_key()
        assert await BatchQueue.try_acquire_queue_gauges_slot(
            conn, owner_token="pod-a", slot_key=default_key, ttl_seconds=first_ttl
        )

        acquired = await BatchQueue.try_acquire_queue_gauges_slot(
            conn_b, owner_token=second_owner, slot_key=second_key or default_key
        )

        assert acquired is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "releaser,released,next_pod_acquires",
        [
            # The holder frees the slot, so the next pod samples at once, not after the TTL.
            ("pod-a", True, True),
            # A pod that lost the slot must not delete the new holder's row.
            ("pod-b", False, False),
        ],
    )
    async def test_release_only_frees_the_holders_slot(self, conn, conn_b, releaser, released, next_pod_acquires):
        assert await BatchQueue.try_acquire_queue_gauges_slot(conn, owner_token="pod-a")

        assert await BatchQueue.release_queue_gauges_slot(conn, owner_token=releaser) is released

        assert await BatchQueue.try_acquire_queue_gauges_slot(conn_b, owner_token="pod-c") is next_pod_acquires

    @pytest.mark.asyncio
    async def test_release_leaves_other_fleets_slots(self, conn, conn_b):
        other_key = "__queue-gauges__:only:cdc"
        assert await BatchQueue.try_acquire_queue_gauges_slot(conn, owner_token="pod-a")
        assert await BatchQueue.try_acquire_queue_gauges_slot(conn, owner_token="pod-a", slot_key=other_key)

        await BatchQueue.release_queue_gauges_slot(conn, owner_token="pod-a")

        assert await BatchQueue.try_acquire_queue_gauges_slot(conn_b, owner_token="pod-b", slot_key=other_key) is False

    @pytest.mark.asyncio
    async def test_gauge_slot_does_not_take_the_sweep_slot(self, conn, conn_b):
        assert await BatchQueue.try_acquire_queue_gauges_slot(conn, owner_token="pod-a")
        assert await BatchQueue.try_acquire_reconcile_sweep_slot(conn_b, owner_token="pod-b") is True


@pytest.mark.django_db(transaction=True)
class TestBatchQueueInsert:
    @pytest.mark.asyncio
    async def test_insert_returns_uuid(self, conn):
        batch_id = await _insert_batch(conn)

        assert len(batch_id) == 36
        assert batch_id.count("-") == 4

    @pytest.mark.asyncio
    async def test_insert_unique_ids(self, conn):
        id1 = await _insert_batch(conn, batch_index=0)
        id2 = await _insert_batch(conn, batch_index=1)

        assert id1 != id2


@pytest.mark.django_db(transaction=True)
class TestBatchQueueGetUnprocessed:
    @pytest.mark.asyncio
    async def test_returns_new_batches(self, conn):
        await _insert_batch(conn, batch_index=0)
        await _insert_batch(conn, batch_index=1)
        await _insert_batch(conn, batch_index=2)

        batches = await _claim(conn)

        assert len(batches) == 3
        assert sorted(b.batch_index for b in batches) == [0, 1, 2]

    @pytest.mark.asyncio
    async def test_skips_succeeded_batches(self, conn):
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="succeeded", attempt=1)

        batches = await _claim(conn)

        assert len(batches) == 0

    @pytest.mark.asyncio
    async def test_returns_waiting_retry_batches(self, conn):
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="waiting_retry", attempt=1)

        batches = await _claim(conn)

        assert len(batches) == 1
        assert batches[0].latest_attempt == 1

    @pytest.mark.asyncio
    async def test_skips_entire_failed_run(self, conn):
        await _insert_batch(conn, batch_index=0, run_uuid="run-fail")
        bid2 = await _insert_batch(conn, batch_index=1, run_uuid="run-fail")
        await BatchQueue.update_status(conn, batch_id=bid2, job_state="failed", attempt=1)

        batches = await _claim(conn)

        assert len(batches) == 0

    @pytest.mark.asyncio
    async def test_respects_limit(self, conn):
        for i in range(10):
            await _insert_batch(conn, batch_index=i)

        batches = await _claim(conn, limit=3)

        assert len(batches) == 3

    @pytest.mark.asyncio
    async def test_excludes_schema_with_in_flight_batch(self, conn):
        # A schema with an executing batch contributes no candidates, even for
        # NULL-status batches from a different (later) run of the same schema.
        executing_bid = await _insert_batch(conn, schema_id="busy", run_uuid="run-a", batch_index=0)
        await _insert_batch(conn, schema_id="busy", run_uuid="run-b", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=executing_bid, job_state="executing", attempt=1)

        batches = await _claim(conn)

        assert batches == []

    @pytest.mark.asyncio
    async def test_in_flight_schema_does_not_starve_other_schemas(self, conn):
        # Regression: a busy schema's older backlog (from a later run) must not fill
        # the LIMIT window ahead of a different schema's claimable work.
        a_exec = await _insert_batch(conn, schema_id="A", run_uuid="a-run-1", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=a_exec, job_state="executing", attempt=1)
        for i in range(5):  # older than B, would fill limit=3 if not excluded
            await _insert_batch(conn, schema_id="A", run_uuid="a-run-2", batch_index=i)
        await _insert_batch(conn, schema_id="B", run_uuid="b-run-1", batch_index=0)  # newest

        batches = await _claim(conn, limit=3)

        assert [b.schema_id for b in batches] == ["B"]
        await _release(conn, batches=batches)

    @pytest.mark.asyncio
    async def test_heavy_team_does_not_monopolize_poll_window(self, conn):
        # One team's deep, older backlog must not fill the whole LIMIT window under
        # global FIFO — round-robin interleaving must still admit another team's newer batch.
        for i in range(5):
            await _insert_batch(conn, team_id=1, schema_id="heavy", run_uuid="heavy-run", batch_index=i)
        await _insert_batch(conn, team_id=2, schema_id="light", run_uuid="light-run", batch_index=0)
        await conn.execute(f"UPDATE {BATCH_TABLE} SET created_at = created_at - interval '1 hour' WHERE team_id = 1")

        batches = await _claim(conn, limit=3)

        assert {b.team_id for b in batches} == {1, 2}
        await _release(conn, batches=batches)

    @pytest.mark.asyncio
    async def test_in_flight_gating_clears_after_terminal_status(self, conn):
        # Once the executing batch is superseded by a terminal status, the schema's
        # queued batches become selectable again.
        exec_bid = await _insert_batch(conn, schema_id="S", run_uuid="run-1", batch_index=0)
        await _insert_batch(conn, schema_id="S", run_uuid="run-2", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=exec_bid, job_state="executing", attempt=1)
        # Backdate the executing row so the succeeded row below is unambiguously
        # the latest for the view's (created_at DESC, id DESC) tie-break.
        await conn.execute(
            f"UPDATE {STATUS_TABLE} SET created_at = created_at - interval '5 seconds' WHERE batch_id = %s",
            [exec_bid],
        )

        assert await _claim(conn) == []

        await BatchQueue.update_status(conn, batch_id=exec_bid, job_state="succeeded", attempt=1)

        batches = await _claim(conn)

        assert [b.run_uuid for b in batches] == ["run-2"]
        await _release(conn, batches=batches)


@pytest.mark.django_db(transaction=True)
class TestBatchQueueUpdateStatus:
    @pytest.mark.asyncio
    async def test_appends_multiple_statuses(self, conn):
        bid = await _insert_batch(conn)

        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="succeeded", attempt=1)

        row = await conn.execute(f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s", [bid])
        count = (await row.fetchone())[0]
        assert count == 2


@pytest.mark.django_db(transaction=True)
class TestBatchQueueFailRun:
    @pytest.mark.asyncio
    async def test_fails_only_pending_batches(self, conn):
        bid1 = await _insert_batch(conn, batch_index=0, run_uuid="run-x")
        await _insert_batch(conn, batch_index=1, run_uuid="run-x")
        await _insert_batch(conn, batch_index=2, run_uuid="run-x")
        await BatchQueue.update_status(conn, batch_id=bid1, job_state="succeeded", attempt=1)

        count = await BatchQueue.fail_run(
            conn, run_uuid="run-x", team_id=1, schema_id="schema-1", reason="test failure"
        )

        assert count == 2

        batches = await _claim(conn)
        assert len(batches) == 0


async def _insert_lease(
    conn: psycopg.AsyncConnection[Any],
    *,
    team_id: int = 1,
    schema_id: str = "schema-1",
    owner: str = OWNER_A,
    expires_in_seconds: int = 300,
) -> None:
    """Insert a lease row directly. Negative ``expires_in_seconds`` makes it already expired."""
    await conn.execute(
        f"INSERT INTO {LEASE_TABLE} (team_id, schema_id, owner_token, expires_at) "
        f"VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
        [team_id, schema_id, owner, expires_in_seconds],
    )


async def _lease_owner(
    conn: psycopg.AsyncConnection[Any], *, team_id: int = 1, schema_id: str = "schema-1"
) -> str | None:
    row = await (
        await conn.execute(
            f"SELECT owner_token FROM {LEASE_TABLE} WHERE team_id = %s AND schema_id = %s", [team_id, schema_id]
        )
    ).fetchone()
    return row[0] if row else None


async def _lease_expiry(conn: psycopg.AsyncConnection[Any], *, team_id: int = 1, schema_id: str = "schema-1") -> Any:
    row = await (
        await conn.execute(
            f"SELECT expires_at FROM {LEASE_TABLE} WHERE team_id = %s AND schema_id = %s", [team_id, schema_id]
        )
    ).fetchone()
    return row[0] if row else None


async def _lease_count(conn: psycopg.AsyncConnection[Any], *, team_id: int = 1, schema_id: str = "schema-1") -> int:
    row = await (
        await conn.execute(
            f"SELECT count(*) FROM {LEASE_TABLE} WHERE team_id = %s AND schema_id = %s", [team_id, schema_id]
        )
    ).fetchone()
    return int(row[0]) if row else 0


async def _write_backdated_status(
    conn: psycopg.AsyncConnection[Any], *, batch_id: str, job_state: str, age_seconds: int, attempt: int = 1
) -> None:
    # Seed through the dual-write, then backdate both clocks, so the log and
    # the state columns stay consistent like they do under real writers.
    await BatchQueue.update_status(conn, batch_id=batch_id, job_state=job_state, attempt=attempt)
    await conn.execute(
        f"UPDATE {STATUS_TABLE} SET created_at = created_at - make_interval(secs => %s) WHERE batch_id = %s",
        [age_seconds, batch_id],
    )
    await conn.execute(
        f"UPDATE {BATCH_TABLE} SET state_changed_at = state_changed_at - make_interval(secs => %s) WHERE id = %s",
        [age_seconds, batch_id],
    )


async def _insert_backdated_executing(
    conn: psycopg.AsyncConnection[Any], *, batch_id: str, age_seconds: int = 120, attempt: int = 1
) -> None:
    await _write_backdated_status(
        conn, batch_id=batch_id, job_state="executing", age_seconds=age_seconds, attempt=attempt
    )


async def _wait_until_a_backend_blocks_on_lock(probe: psycopg.AsyncConnection[Any], *, timeout: float = 5.0) -> None:
    """Poll until some backend is parked waiting on a lock (the isolated test DB
    has no other traffic, so this is the requeue blocking behind the owner)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cur = await probe.execute("SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' LIMIT 1")
        if await cur.fetchone() is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("no backend ever blocked on a lock")


@pytest.mark.django_db(transaction=True)
class TestBatchQueueGroupLease:
    @pytest.mark.asyncio
    async def test_live_lease_excludes_other_owner(self, conn, conn_b):
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=0)
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=1)
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=2)

        batches = await _claim(conn, owner=OWNER_A)
        assert len(batches) == 3
        assert await _lease_owner(conn, schema_id="s1") == OWNER_A

        batches_b = await _claim(conn_b, owner=OWNER_B)
        assert len(batches_b) == 0, "another owner must not claim a group with a live lease"

        await _release(conn, batches=batches, owner=OWNER_A)
        assert await _lease_owner(conn, schema_id="s1") is None

        batches_b = await _claim(conn_b, owner=OWNER_B)
        assert len(batches_b) == 3, "the group is claimable once its lease is released"
        assert await _lease_owner(conn, schema_id="s1") == OWNER_B

    @pytest.mark.asyncio
    async def test_same_owner_reclaim_is_idempotent(self, conn):
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=0)
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=1)

        first = await _claim(conn, owner=OWNER_A)
        assert len(first) == 2
        expiry_1 = await _lease_expiry(conn, schema_id="s1")

        # Re-claiming the same group renews (no ON CONFLICT error, single lease row, later expiry).
        second = await _claim(conn, owner=OWNER_A)
        assert len(second) == 2
        assert await _lease_count(conn, schema_id="s1") == 1
        assert await _lease_expiry(conn, schema_id="s1") >= expiry_1

    @pytest.mark.asyncio
    async def test_different_keys_lease_independently(self, conn, conn_b):
        await _insert_batch(conn, team_id=1, schema_id="s1")
        await _insert_batch(conn, team_id=2, schema_id="s2")

        batches_a = await _claim(conn, owner=OWNER_A)
        assert len(batches_a) == 2

        await _release(conn, batches=[b for b in batches_a if b.schema_id == "s1"], owner=OWNER_A)

        batches_b = await _claim(conn_b, owner=OWNER_B)
        assert len(batches_b) == 1, "only the released group is reclaimable"
        assert batches_b[0].schema_id == "s1"

    @pytest.mark.asyncio
    async def test_expired_lease_is_reclaimed(self, conn, conn_b):
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=0)
        await _insert_batch(conn, team_id=1, schema_id="s1", batch_index=1)
        # A previous owner died without releasing; its lease has already expired.
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=-1)

        batches = await _claim(conn_b, owner=OWNER_B)

        assert len(batches) == 2, "an expired lease must not block a new owner"
        assert await _lease_owner(conn, schema_id="s1") == OWNER_B
        assert await _lease_expiry(conn, schema_id="s1") is not None

    @pytest.mark.asyncio
    async def test_release_does_not_delete_another_owners_lease(self, conn):
        # A slow group whose lease already expired and was reclaimed by another pod
        # must not delete the new owner's lease when its own finally-block releases.
        await _insert_batch(conn, team_id=1, schema_id="s1")
        claimed = await _claim(conn, owner=OWNER_B)
        assert await _lease_owner(conn, schema_id="s1") == OWNER_B

        # The old owner (A) tries to release the same group; its token no longer matches.
        await _release(conn, batches=claimed, owner=OWNER_A)

        assert await _lease_owner(conn, schema_id="s1") == OWNER_B, "a non-owner release must be a no-op"


@pytest.mark.django_db(transaction=True)
class TestBatchQueueLeaseRenewal:
    @pytest.mark.asyncio
    async def test_renew_extends_expiry_for_owner(self, conn):
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=10)
        before = await _lease_expiry(conn, schema_id="s1")

        renewed = await BatchQueue.renew_lease(
            conn, team_id=1, schema_id="s1", owner_token=OWNER_A, lease_ttl_seconds=300
        )

        assert renewed is True
        assert await _lease_expiry(conn, schema_id="s1") > before

    @pytest.mark.asyncio
    async def test_renew_returns_false_for_non_owner(self, conn):
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=300)

        renewed = await BatchQueue.renew_lease(
            conn, team_id=1, schema_id="s1", owner_token=OWNER_B, lease_ttl_seconds=300
        )

        assert renewed is False, "a non-owner cannot renew the lease"

    @pytest.mark.asyncio
    async def test_renew_returns_false_when_absent(self, conn):
        renewed = await BatchQueue.renew_lease(
            conn, team_id=1, schema_id="s1", owner_token=OWNER_A, lease_ttl_seconds=300
        )

        assert renewed is False

    @pytest.mark.asyncio
    async def test_renew_of_expired_lease_returns_false(self, conn):
        # Expiry is terminal: an owner whose lease lapsed (e.g. a >TTL connectivity
        # blip) must not resurrect it and finish over a recovery re-queue.
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=-1)

        renewed = await BatchQueue.renew_lease(
            conn, team_id=1, schema_id="s1", owner_token=OWNER_A, lease_ttl_seconds=300
        )

        assert renewed is False, "the owner of an expired lease must abandon, not renew"

    @pytest.mark.parametrize("expires_in_seconds,deleted", [(-1, True), (300, False)])
    @pytest.mark.asyncio
    async def test_sweep_delete_removes_only_the_expired_corpse(self, conn, expires_in_seconds, deleted):
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=expires_in_seconds)

        await BatchQueue.delete_expired_lease(conn, team_id=1, schema_id="s1")

        assert (await _lease_count(conn, schema_id="s1") == 0) is deleted
        renewed = await BatchQueue.renew_lease(
            conn, team_id=1, schema_id="s1", owner_token=OWNER_A, lease_ttl_seconds=300
        )
        assert renewed is (not deleted), "delete must fence the old owner without touching live leases"


@pytest.mark.django_db(transaction=True)
class TestLeaseLockOrder:
    # Every multi-row lease statement must lock rows in ascending (team_id, schema_id).
    # Pods claim and release overlapping group sets constantly, so two statements that
    # disagree on the order deadlock as soon as their sets cross. Blocking one row in the
    # middle of the set and asking which of the others are already locked pins the order
    # without needing a deadlock to actually happen.

    GROUPS = [(team_id, f"schema-{team_id}") for team_id in range(1, 6)]
    BLOCKED_INDEX = 2  # the middle group, so both an earlier and a later row are observable

    async def _await_lock_wait(self, probe: psycopg.AsyncConnection[Any], backend_pid: int) -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            row = await (
                await probe.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (backend_pid,))
            ).fetchone()
            if row is not None and row[0] == "Lock":
                return
            await asyncio.sleep(0.02)
        raise AssertionError("the statement under test never blocked on the group we locked")

    async def _is_locked(self, probe: psycopg.AsyncConnection[Any], team_id: int, schema_id: str) -> bool:
        try:
            await probe.execute(
                f"SELECT 1 FROM {LEASE_TABLE} WHERE team_id = %s AND schema_id = %s FOR UPDATE NOWAIT",
                (team_id, schema_id),
            )
        except psycopg.errors.LockNotAvailable:
            return True
        return False

    @pytest.mark.parametrize("statement", ["claim", "unlock"])
    @pytest.mark.asyncio
    async def test_multi_group_statements_lock_in_ascending_key_order(self, conn, conn_b, _db_url, statement):
        for team_id, schema_id in self.GROUPS:
            await _insert_batch(
                conn, team_id=team_id, schema_id=schema_id, job_id=f"job-{team_id}", run_uuid=f"run-{team_id}"
            )
        batches = await _claim(conn, owner=OWNER_A, limit=50)
        assert len(batches) == len(self.GROUPS)

        run: Coroutine[Any, Any, object]
        if statement == "claim":
            # Re-claiming has to lock the existing rows, so expire them rather than delete.
            await conn.execute(f"UPDATE {LEASE_TABLE} SET expires_at = now() - interval '1 second'")
            run = _claim(conn_b, owner=OWNER_A, limit=50)
        else:
            run = BatchQueue.unlock_for_batches(conn_b, batches=batches, owner_token=OWNER_A)

        blocked_team_id, blocked_schema_id = self.GROUPS[self.BLOCKED_INDEX]
        blocker = await psycopg.AsyncConnection.connect(_db_url)
        probe = await psycopg.AsyncConnection.connect(_db_url, autocommit=True)
        try:
            await blocker.execute(
                f"SELECT 1 FROM {LEASE_TABLE} WHERE team_id = %s AND schema_id = %s FOR UPDATE",
                (blocked_team_id, blocked_schema_id),
            )

            task = asyncio.create_task(run)
            await self._await_lock_wait(probe, conn_b.info.backend_pid)

            locked = [await self._is_locked(probe, team_id, schema_id) for team_id, schema_id in self.GROUPS]
            await blocker.rollback()
            await asyncio.wait_for(task, timeout=10.0)
        finally:
            await blocker.close()
            await probe.close()

        # Everything below the blocked group is already locked; nothing above it has been
        # touched. Plan order would leave an arbitrary subset locked instead.
        assert locked == [index <= self.BLOCKED_INDEX for index in range(len(self.GROUPS))]

    @pytest.mark.asyncio
    async def test_skip_locked_unlock_releases_free_groups_without_waiting(self, conn, conn_b, _db_url):
        for team_id, schema_id in self.GROUPS:
            await _insert_batch(
                conn, team_id=team_id, schema_id=schema_id, job_id=f"job-{team_id}", run_uuid=f"run-{team_id}"
            )
        batches = await _claim(conn, owner=OWNER_A, limit=50)

        blocked_team_id, blocked_schema_id = self.GROUPS[self.BLOCKED_INDEX]
        blocker = await psycopg.AsyncConnection.connect(_db_url)
        try:
            await blocker.execute(
                f"SELECT 1 FROM {LEASE_TABLE} WHERE team_id = %s AND schema_id = %s FOR UPDATE",
                (blocked_team_id, blocked_schema_id),
            )
            await asyncio.wait_for(
                BatchQueue.unlock_for_batches(conn_b, batches=batches, owner_token=OWNER_A, skip_locked=True),
                timeout=10.0,
            )
        finally:
            await blocker.rollback()
            await blocker.close()

        remaining = [
            await _lease_count(conn, team_id=team_id, schema_id=schema_id) for team_id, schema_id in self.GROUPS
        ]
        assert remaining == [int(index == self.BLOCKED_INDEX) for index in range(len(self.GROUPS))]


@pytest.mark.django_db(transaction=True)
class TestVerifyGroupLeaseSync:
    # Must agree with the async verify_advisory_lock predicate: a divergence
    # (e.g. dropping the expiry check) silently disarms the pre-commit guard.
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "lease_expires_in,checked_owner,expected",
        [
            (300, OWNER_A, True),  # live lease, right owner
            (-1, OWNER_A, False),  # expired lease
            (300, OWNER_B, False),  # live lease held by someone else
            (None, OWNER_A, False),  # no lease row at all
        ],
    )
    async def test_matches_lease_state(self, conn, _db_url, lease_expires_in, checked_owner, expected):
        if lease_expires_in is not None:
            await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=lease_expires_in)

        owns = BatchQueue.verify_group_lease_sync(
            _db_url, team_id=1, schema_id="s1", owner_token=checked_owner, connect_timeout_seconds=5
        )

        assert owns is expected

    @pytest.fixture(autouse=True)
    def _fresh_pool(self):
        _SYNC_POOLS.clear()
        yield
        for pool in _SYNC_POOLS.values():
            for pooled in pool._idle:
                pooled.close()
        _SYNC_POOLS.clear()

    @pytest.mark.asyncio
    async def test_consecutive_checks_reuse_one_connection(self, conn, _db_url):
        # Every in-flight batch verifies its lease before each lasting side effect; dialing the queue
        # DB for each check was a connection setup per batch.
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=300)

        with patch(f"{_JOBS_DB}.psycopg.connect", wraps=psycopg.connect) as connect:
            for _ in range(3):
                assert BatchQueue.verify_group_lease_sync(
                    _db_url, team_id=1, schema_id="s1", owner_token=OWNER_A, connect_timeout_seconds=5
                )

        connect.assert_called_once()
        pool = _sync_connection_pool(_db_url, 5)
        assert pool.idle_count == 1
        # The queue DB sits behind a transaction pooler: psycopg's default prepare_threshold
        # would server-prepare a statement after 5 identical executions on this long-lived
        # pooled connection, and a later Bind can land on a backend that never parsed it
        # ("unable to bind ... cannot get parse message").
        assert pool._idle[0].prepare_threshold is None

    @pytest.mark.asyncio
    async def test_a_dropped_pooled_connection_is_replaced_not_reported_as_a_lost_lease(self, conn, _db_url):
        # A pooler cull or failover closes idle server sessions behind the pool's back. The check must
        # answer from a fresh connection: raising here makes the caller abandon a batch it still owns.
        await _insert_lease(conn, team_id=1, schema_id="s1", owner=OWNER_A, expires_in_seconds=300)
        assert BatchQueue.verify_group_lease_sync(
            _db_url, team_id=1, schema_id="s1", owner_token=OWNER_A, connect_timeout_seconds=5
        )
        pool = _sync_connection_pool(_db_url, 5)
        (pooled,) = pool._idle
        # Kill the server side of the pooled session so the next query on it fails mid-flight.
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid = %s",
            [pooled.info.backend_pid],
        )

        with patch(f"{_JOBS_DB}.psycopg.connect", wraps=psycopg.connect) as connect:
            owns = BatchQueue.verify_group_lease_sync(
                _db_url, team_id=1, schema_id="s1", owner_token=OWNER_A, connect_timeout_seconds=5
            )

        assert owns is True
        connect.assert_called_once()
        assert pooled.closed
        assert pool.idle_count == 1 and pool._idle[0] is not pooled


@pytest.mark.django_db(transaction=True)
class TestQueueFreshnessProbe:
    @staticmethod
    async def _freshness(conn, *, backlog_threshold_seconds: int = 900):
        return await BatchQueue.get_queue_freshness(conn, backlog_threshold_seconds=backlog_threshold_seconds)

    @pytest.mark.asyncio
    async def test_reports_only_batches_never_picked_up(self, conn):
        empty = await self._freshness(conn)
        assert (empty.slot_wait_age_seconds, empty.serialized_age_seconds) == (None, None)

        bid = await _insert_batch(conn)
        assert (await self._freshness(conn)).slot_wait_age_seconds is not None

        # Any status row means the batch was picked up — it must stop counting.
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
        picked_up = await self._freshness(conn)
        assert (picked_up.slot_wait_age_seconds, picked_up.serialized_age_seconds) == (None, None)

    @pytest.mark.asyncio
    async def test_batch_blocked_behind_failed_sibling_is_not_queue_lag(self, conn):
        # The claim query refuses a run that holds a failed batch, so its pending siblings
        # can never be picked up. Counting their age made the gauge climb at one second
        # per second until retention pruned them.
        failed = await _insert_batch(conn, batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, batch_index=1)

        freshness = await self._freshness(conn)

        assert freshness.slot_wait_age_seconds is None
        assert freshness.blocked_batches == 1

    @pytest.mark.asyncio
    async def test_a_healthy_run_is_unaffected_by_another_runs_failure(self, conn):
        failed = await _insert_batch(conn, run_uuid="run-dead", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, run_uuid="run-dead", batch_index=1)
        await _insert_batch(conn, run_uuid="run-live", batch_index=0)

        freshness = await self._freshness(conn)

        assert freshness.slot_wait_age_seconds is not None
        assert freshness.blocked_batches == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "siblings,expected_lane",
        [
            ([("run-1", "executing")], "serialized"),
            # The busy check is per group, not per run, matching the claim query's schema-busy gate.
            ([("run-2", "executing")], "serialized"),
            ([("run-1", "succeeded")], "slot_wait"),
            ([("run-1", "waiting")], "slot_wait"),
            ([("run-2", "failed")], "slot_wait"),
            # A blocked run stays out of both ages, also when its group is busy.
            ([("run-1", "failed"), ("run-2", "executing")], "blocked"),
        ],
    )
    async def test_an_executing_batch_in_the_group_moves_the_pending_age_to_the_serialized_lane(
        self, conn, siblings, expected_lane
    ):
        for run_uuid, state in siblings:
            sibling = await _insert_batch(conn, run_uuid=run_uuid, batch_index=0)
            await BatchQueue.update_status(conn, batch_id=sibling, job_state=state, attempt=1)
        await _insert_batch(conn, run_uuid="run-1", batch_index=1)

        freshness = await self._freshness(conn, backlog_threshold_seconds=0)

        assert (
            freshness.slot_wait_age_seconds is not None,
            freshness.serialized_age_seconds is not None,
            freshness.backlogged_groups,
            freshness.blocked_batches,
        ) == {
            "slot_wait": (True, False, 1, 0),
            "serialized": (False, True, 0, 0),
            "blocked": (False, False, 0, 1),
        }[expected_lane]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "threshold_seconds,expected_groups",
        [
            (0, 2),  # everything waiting is past a zero threshold
            (900, 0),  # nothing has waited 15 minutes in a fresh table
        ],
    )
    async def test_backlogged_groups_counts_distinct_groups_past_the_threshold(
        self, conn, threshold_seconds, expected_groups
    ):
        await _insert_batch(conn, team_id=1, schema_id="schema-a", run_uuid="run-a")
        await _insert_batch(conn, team_id=1, schema_id="schema-b", run_uuid="run-b")
        # Same group, second batch: breadth counts groups, not batches.
        await _insert_batch(conn, team_id=1, schema_id="schema-b", run_uuid="run-b", batch_index=1)

        freshness = await self._freshness(conn, backlog_threshold_seconds=threshold_seconds)

        assert freshness.backlogged_groups == expected_groups

    @pytest.mark.asyncio
    async def test_blocked_batches_do_not_count_as_backlogged_groups(self, conn):
        failed = await _insert_batch(conn, batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, batch_index=1)

        freshness = await self._freshness(conn, backlog_threshold_seconds=0)

        assert freshness.backlogged_groups == 0

    @pytest.mark.asyncio
    async def test_probe_uses_the_partial_indexes_and_probes_each_run_and_group_once(self, conn):
        # An inlined CTE copies each EXISTS into every FILTER that reads it,
        # which ran the failed-run probe up to three times per pending batch in production.
        # The executing check is a join, so the failed-run probe is the only SubPlan.
        await _seed_gate_probe_population(conn)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute("EXPLAIN (FORMAT TEXT) " + _queue_freshness_sql(), {"backlog_threshold": 900})
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")

        assert "sb_claimable_idx" in plan
        assert "sb_run_gate_idx" in plan
        assert "sb_schema_busy_idx" in plan
        assert plan.count("SubPlan") == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("probe", ["freshness", "depth"])
    async def test_probe_gives_up_at_its_statement_timeout_without_changing_the_session(self, conn, conn_b, probe):
        await conn.execute("SET statement_timeout = 0")
        # A lock the probe must wait for stands in for a struggling queue DB.
        async with conn_b.transaction():
            await conn_b.execute(f"LOCK TABLE {BATCH_TABLE} IN ACCESS EXCLUSIVE MODE")
            with pytest.raises(psycopg.errors.QueryCanceled):
                if probe == "freshness":
                    await BatchQueue.get_queue_freshness(conn, backlog_threshold_seconds=900, statement_timeout_ms=50)
                else:
                    await BatchQueue.get_queue_depth(conn, statement_timeout_ms=50)

        cur = await conn.execute("SHOW statement_timeout")
        assert (await cur.fetchone())[0] == "0"


@pytest.mark.django_db(transaction=True)
class TestOldestNonTerminalBatchAge:
    @pytest.mark.parametrize(
        "job_state,expect_pending",
        [
            (None, True),  # never claimed
            ("executing", True),
            ("waiting_retry", True),
            ("succeeded", False),
            ("failed", False),
        ],
    )
    @pytest.mark.asyncio
    async def test_counts_only_non_terminal_states(self, conn, sync_conn, job_state, expect_pending):
        bid = await _insert_batch(conn)
        if job_state is not None:
            await BatchQueue.update_status(conn, batch_id=bid, job_state=job_state, attempt=1)

        age = BatchQueue.get_oldest_non_terminal_batch_age_seconds(sync_conn, team_id=1, schema_ids=["schema-1"])

        if expect_pending:
            assert age is not None and age >= 0
        else:
            assert age is None

    @pytest.mark.asyncio
    async def test_scoped_to_team_and_schemas(self, conn, sync_conn):
        await _insert_batch(conn)

        assert (
            BatchQueue.get_oldest_non_terminal_batch_age_seconds(sync_conn, team_id=1, schema_ids=["other-schema"])
            is None
        )
        assert (
            BatchQueue.get_oldest_non_terminal_batch_age_seconds(sync_conn, team_id=2, schema_ids=["schema-1"]) is None
        )
        assert (
            BatchQueue.get_oldest_non_terminal_batch_age_seconds(
                sync_conn, team_id=1, schema_ids=["schema-1", "other-schema"]
            )
            is not None
        )

    @pytest.mark.asyncio
    async def test_dead_run_remnants_do_not_count(self, conn, sync_conn):
        # A batch enqueued into a run after fail_run swept it stays 'pending' but can
        # never be claimed; counting it would hold the CDC backpressure guard down for
        # the whole pruning window (a full extraction stop for the source).
        failed = await _insert_batch(conn, run_uuid="dead-run", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, run_uuid="dead-run", batch_index=1)

        assert (
            BatchQueue.get_oldest_non_terminal_batch_age_seconds(sync_conn, team_id=1, schema_ids=["schema-1"]) is None
        )

        await _insert_batch(conn, run_uuid="live-run", batch_index=0)

        assert (
            BatchQueue.get_oldest_non_terminal_batch_age_seconds(sync_conn, team_id=1, schema_ids=["schema-1"])
            is not None
        )


@pytest.mark.django_db(transaction=True)
class TestGroupLeaseRecovery:
    @pytest.mark.asyncio
    async def test_absent_lease_orphan_is_recovered(self, conn):
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120, attempt=1)

        stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)

        assert len(stale) == 1
        assert str(stale[0].id) == bid
        assert stale[0].latest_attempt == 1

    @pytest.mark.asyncio
    async def test_expired_lease_orphan_is_recovered(self, conn):
        """The prod-US wedge, in lease terms.

        A pod is SIGKILLed mid-group and never releases ownership; its lease
        expires. Recovery must reclaim the orphaned 'executing' batch off the
        expired lease. The old advisory lock had no expiry, so an orphaned owner
        (SIGKILL / pgbouncer session lingering / node loss) blocked recovery
        indefinitely — the wedge. An expired lease cannot.
        """
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120)
        await _insert_lease(conn, owner=OWNER_A, expires_in_seconds=-1)

        stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)

        assert len(stale) == 1
        assert str(stale[0].id) == bid

    @pytest.mark.asyncio
    async def test_live_lease_shields_executing_from_recovery(self, conn):
        """A live lease means the owner is alive (heartbeating); its group is never reclaimed.

        This is the discriminating guard for the lease behaviour: the batch's
        'executing' status is already past the grace window, so the only thing
        keeping recovery from reclaiming it is the live lease. The pre-lease sweep
        had no lease awareness and would reclaim it here.
        """
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120)
        await _insert_lease(conn, owner=OWNER_A, expires_in_seconds=300)

        stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)

        assert stale == [], "a live lease shields its group from recovery"

    @pytest.mark.asyncio
    async def test_grace_shields_recent_executing(self, conn):
        bid = await _insert_batch(conn)
        # Fresh 'executing', no lease: still must wait out the grace window before recovery.
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)

        assert await BatchQueue.get_stale_executing(conn, grace_seconds=3600) == []

    @pytest.mark.asyncio
    async def test_grace_lets_aged_executing_through(self, conn):
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120)

        stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)
        assert len(stale) == 1
        assert str(stale[0].id) == bid


@pytest.mark.django_db(transaction=True)
class TestBatchQueueRetryBackoff:
    @pytest.mark.asyncio
    async def test_backoff_gates_fresh_waiting_retry(self, conn):
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="waiting_retry", attempt=1)

        # With a large backoff base, the just-failed batch isn't picked up.
        assert await _claim(conn, retry_backoff_base_seconds=3600) == []

        # With backoff disabled, it's eligible immediately.
        batches = await _claim(conn, retry_backoff_base_seconds=0)
        assert len(batches) == 1
        await _release(conn, batches=batches)

    @pytest.mark.asyncio
    async def test_backoff_scales_with_attempt(self, conn):
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="waiting_retry", attempt=3)
        # Backdate both the status log (audit trail) and the state column
        # (the backoff clock the claim reads) by 10 seconds.
        await conn.execute(
            f"UPDATE {STATUS_TABLE} SET created_at = created_at - interval '10 seconds' WHERE batch_id = %s",
            [bid],
        )
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET state_changed_at = state_changed_at - interval '10 seconds' WHERE id = %s",
            [bid],
        )

        # base=5, attempt=3 -> 15s required, only 10s elapsed: blocked.
        assert await _claim(conn, retry_backoff_base_seconds=5) == []

        # base=3, attempt=3 -> 9s required, 10s elapsed: eligible.
        batches = await _claim(conn, retry_backoff_base_seconds=3)
        assert len(batches) == 1
        await _release(conn, batches=batches)

    @pytest.mark.asyncio
    async def test_backoff_does_not_gate_first_pickup(self, conn):
        # batches with no status rows (s.batch_id IS NULL) must always be eligible,
        # regardless of the backoff knob.
        await _insert_batch(conn)
        batches = await _claim(conn, retry_backoff_base_seconds=3600)
        assert len(batches) == 1
        await _release(conn, batches=batches)


class TestPendingBatchToExportSignal:
    def test_maps_all_fields(self):
        batch = PendingBatch(
            id="00000000-0000-0000-0000-000000000001",
            team_id=42,
            schema_id="schema-1",
            source_id="source-1",
            job_id="job-1",
            run_uuid="run-1",
            batch_index=3,
            s3_path="s3://bucket/data.parquet",
            row_count=500,
            byte_size=2048,
            is_final_batch=True,
            total_batches=4,
            total_rows=2000,
            sync_type="incremental",
            cumulative_row_count=1500,
            resource_name="users",
            is_resume=True,
            is_first_ever_sync=False,
            metadata={
                "timestamp_ns": 123456789,
                "data_folder": "/tmp/data",
                "primary_keys": ["id"],
                "cdc_write_mode": "upsert",
                "replace_scope": {"column": "_file_name", "manifest_path": "s3://bucket/replace_scope.parquet"},
            },
            latest_attempt=2,
        )

        signal = batch.to_export_signal()

        assert signal["team_id"] == 42
        assert signal["job_id"] == "job-1"
        assert signal["schema_id"] == "schema-1"
        assert signal["batch_index"] == 3
        assert signal["is_final_batch"] is True
        assert signal["total_batches"] == 4
        assert signal["sync_type"] == "incremental"
        assert signal["cumulative_row_count"] == 1500
        assert signal["is_resume"] is True
        assert signal["timestamp_ns"] == 123456789
        assert signal["data_folder"] == "/tmp/data"
        assert signal["primary_keys"] == ["id"]
        assert signal["cdc_write_mode"] == "upsert"
        # Without the scope the loader would append the run's rows next to the rows they replace.
        assert ExportSignalMessage.from_dict(signal).replace_scope == ReplaceScopeRef(
            column="_file_name", manifest_path="s3://bucket/replace_scope.parquet"
        )


@pytest.mark.django_db(transaction=True)
class TestGetRunActivitySummary:
    WF_RUN_ID = "wf-run-1"

    def _summary(self, sync_conn: psycopg.Connection[Any]):
        return BatchQueue.get_run_activity_summary(sync_conn, job_id="job-1", workflow_run_id=self.WF_RUN_ID)

    @pytest.mark.parametrize("age_hours,expect_stale", [(0, False), (7, True)])
    @pytest.mark.asyncio
    async def test_unclaimed_batches_are_non_terminal_and_stale_only_after_grace(
        self, conn, sync_conn, age_hours, expect_stale
    ):
        # Unclaimed batches (no status rows yet) must read as live backlog, not batch-less;
        # only after the grace window with zero activity does the run become stealable.
        bid = await _insert_batch(conn, metadata={"workflow_run_id": self.WF_RUN_ID})
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET created_at = now() - make_interval(hours => %s) WHERE id = %s",
            (age_hours, bid),
        )

        summary = self._summary(sync_conn)

        assert summary.has_batches is True
        assert summary.has_non_terminal is True
        assert summary.is_stale is expect_stale

    @pytest.mark.asyncio
    async def test_partially_loaded_run_counts_unclaimed_backlog(self, conn, sync_conn):
        # Some batches succeeded, the rest unclaimed: mid-load, not all-terminal.
        done = await _insert_batch(conn, batch_index=0, metadata={"workflow_run_id": self.WF_RUN_ID})
        await BatchQueue.update_status(conn, batch_id=done, job_state="succeeded", attempt=1)
        await _insert_batch(conn, batch_index=1, metadata={"workflow_run_id": self.WF_RUN_ID})

        summary = self._summary(sync_conn)

        assert summary.has_non_terminal is True
        assert summary.is_stale is False

    @pytest.mark.asyncio
    async def test_all_terminal_batches_report_no_non_terminal(self, conn, sync_conn):
        # Every batch terminal but the job still RUNNING (final batch never
        # enqueued) is genuinely abandoned and must remain stealable.
        for i in range(2):
            bid = await _insert_batch(conn, batch_index=i, metadata={"workflow_run_id": self.WF_RUN_ID})
            await BatchQueue.update_status(conn, batch_id=bid, job_state="succeeded", attempt=1)

        summary = self._summary(sync_conn)

        assert summary.has_batches is True
        assert summary.has_non_terminal is False

    @pytest.mark.asyncio
    async def test_other_runs_batches_do_not_count(self, conn, sync_conn):
        await _insert_batch(conn, metadata={"workflow_run_id": "other-wf-run"})

        summary = self._summary(sync_conn)

        assert summary.has_batches is False
        assert summary.has_non_terminal is False
        assert summary.is_stale is True

    @pytest.mark.asyncio
    async def test_recent_producer_inserts_do_not_reset_staleness(self, conn, sync_conn):
        # A streaming producer kept dead-loader runs "active" for a whole outage:
        # only loader progress may reset the staleness clock.
        old = await _insert_batch(conn, batch_index=0, metadata={"workflow_run_id": self.WF_RUN_ID})
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '7 hours' WHERE id = %s",
            (old,),
        )
        await _insert_batch(conn, batch_index=1, metadata={"workflow_run_id": self.WF_RUN_ID})

        summary = self._summary(sync_conn)

        assert summary.has_non_terminal is True
        assert summary.is_stale is True

    @pytest.mark.asyncio
    async def test_old_status_write_is_stale_despite_new_batches(self, conn, sync_conn):
        # The loader last made progress hours ago; fresh producer inserts must not hide that.
        claimed = await _insert_batch(conn, batch_index=0, metadata={"workflow_run_id": self.WF_RUN_ID})
        await BatchQueue.update_status(conn, batch_id=claimed, job_state="executing", attempt=1)
        await conn.execute(
            f"UPDATE {STATUS_TABLE} SET created_at = now() - interval '7 hours' WHERE batch_id = %s",
            (claimed,),
        )
        await _insert_batch(conn, batch_index=1, metadata={"workflow_run_id": self.WF_RUN_ID})

        summary = self._summary(sync_conn)

        assert summary.has_non_terminal is True
        assert summary.is_stale is True

    @pytest.mark.asyncio
    async def test_recent_status_write_keeps_old_backlog_active(self, conn, sync_conn):
        # A slow-but-alive loader (old unclaimed backlog, fresh status writes) must not be stolen from.
        old = await _insert_batch(conn, batch_index=0, metadata={"workflow_run_id": self.WF_RUN_ID})
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '7 hours' WHERE id = %s",
            (old,),
        )
        claimed = await _insert_batch(conn, batch_index=1, metadata={"workflow_run_id": self.WF_RUN_ID})
        await BatchQueue.update_status(conn, batch_id=claimed, job_state="executing", attempt=1)

        summary = self._summary(sync_conn)

        assert summary.has_non_terminal is True
        assert summary.is_stale is False


@pytest.mark.django_db(transaction=True)
class TestGetRunsWithOrphanedBatches:
    """The orphan drain: runs holding a failed batch that still have non-terminal batches behind it."""

    @pytest.mark.asyncio
    async def test_returns_nothing_when_no_run_has_failed(self, conn):
        await _insert_batch(conn, run_uuid="run-live", batch_index=0)

        assert await BatchQueue.get_runs_with_orphaned_batches(conn, limit=10) == []

    @pytest.mark.asyncio
    async def test_returns_nothing_when_a_failed_run_has_no_leftovers(self, conn):
        # fail_run already retired everything: there is nothing left to drain.
        failed = await _insert_batch(conn, batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)

        assert await BatchQueue.get_runs_with_orphaned_batches(conn, limit=10) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "leftover_state,expected",
        [
            ("pending", [("run-1", 1)]),
            ("waiting_retry", [("run-1", 1)]),
            # Deliberately not claimable, and outside sb_claimable_idx. Widening the
            # candidate states to reach it costs a seq scan of every partition.
            ("waiting", []),
            # A consumer is working this one, or the stale-executing sweep owns it.
            ("executing", []),
        ],
    )
    async def test_finds_the_leftover_states_a_consumer_could_have_claimed(self, conn, leftover_state, expected):
        failed = await _insert_batch(conn, batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        leftover = await _insert_batch(conn, batch_index=1)
        await conn.execute(f"UPDATE {BATCH_TABLE} SET latest_state = %s WHERE id = %s", (leftover_state, leftover))

        orphaned = await BatchQueue.get_runs_with_orphaned_batches(conn, limit=10)

        assert [(r.run_uuid, r.non_terminal_batches) for r in orphaned] == expected

    @pytest.mark.asyncio
    async def test_candidate_scan_can_use_the_claimable_index(self, conn):
        # The candidate states must stay exactly sb_claimable_idx's. Adding 'waiting' or
        # 'executing' puts the scan outside the partial index and the planner falls back to
        # a parallel seq scan of every partition — 12x the cost on the production queue,
        # once per reconcile interval.
        failed = await _insert_batch(conn, batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, batch_index=1)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute(
                "EXPLAIN (FORMAT TEXT) " + _orphaned_candidate_runs_sql(),
                {"limit": 100},
            )
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")

        assert "sb_claimable_idx" in plan

    @pytest.mark.asyncio
    async def test_oldest_run_first_so_the_limit_cannot_starve_the_backlog(self, conn):
        # get_failed_runs is newest-first inside a lookback, which is exactly how a run's
        # leftovers become unreachable. This pass must walk the other way.
        for run_uuid, age_hours in (("run-new", 1), ("run-old", 48), ("run-mid", 12)):
            failed = await _insert_batch(conn, run_uuid=run_uuid, batch_index=0)
            await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
            leftover = await _insert_batch(conn, run_uuid=run_uuid, batch_index=1)
            await conn.execute(
                f"UPDATE {BATCH_TABLE} SET created_at = now() - make_interval(hours => %s) WHERE id = %s",
                (age_hours, leftover),
            )

        orphaned = await BatchQueue.get_runs_with_orphaned_batches(conn, limit=2)

        assert [r.run_uuid for r in orphaned] == ["run-old", "run-mid"]

    @pytest.mark.asyncio
    async def test_another_runs_failure_does_not_pull_in_a_healthy_run(self, conn):
        failed = await _insert_batch(conn, run_uuid="run-dead", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, run_uuid="run-dead", batch_index=1)
        await _insert_batch(conn, run_uuid="run-live", batch_index=0)

        orphaned = await BatchQueue.get_runs_with_orphaned_batches(conn, limit=10)

        assert [r.run_uuid for r in orphaned] == ["run-dead"]


@pytest.mark.django_db(transaction=True)
class TestGetStaleStrandedRuns:
    """The abandoned-run query: non-terminal batches, no live lease, no loader progress past the threshold."""

    STALE = 3600  # seconds; batches are backdated well past this to read as stale

    async def _stale_pending(self, conn: psycopg.AsyncConnection[Any], **overrides: Any) -> str:
        bid = await _insert_batch(conn, **overrides)
        await conn.execute(f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '2 hours' WHERE id = %s", (bid,))
        return bid

    async def _run(self, conn: psycopg.AsyncConnection[Any]):
        return await BatchQueue.get_stale_stranded_runs(conn, stale_seconds=self.STALE, limit=100)

    @pytest.mark.asyncio
    async def test_returns_abandoned_run(self, conn):
        await self._stale_pending(
            conn, batch_index=0, run_uuid="strand", job_id="job-s", metadata={"workflow_run_id": "wf-s"}
        )
        await self._stale_pending(
            conn, batch_index=1, run_uuid="strand", job_id="job-s", metadata={"workflow_run_id": "wf-s"}
        )

        refs = await self._run(conn)

        assert len(refs) == 1
        ref = refs[0]
        assert (ref.run_uuid, ref.job_id, ref.team_id, ref.schema_id) == ("strand", "job-s", 1, "schema-1")
        assert ref.workflow_run_id == "wf-s"
        assert ref.non_terminal_batches == 2

    @pytest.mark.asyncio
    async def test_excludes_group_with_live_lease(self, conn):
        # A live lease means a pod is actively working the group — failing it would kill an in-flight load.
        await self._stale_pending(conn, run_uuid="leased")
        await _insert_lease(conn, expires_in_seconds=300)

        assert await self._run(conn) == []

    @pytest.mark.asyncio
    async def test_excludes_run_with_recent_loader_progress(self, conn):
        # Oldest batch is old, but the loader just succeeded one: slow-but-live, not abandoned. Guards
        # against the staleness clock counting batch age instead of loader progress.
        await self._stale_pending(conn, batch_index=0, run_uuid="live")
        done = await self._stale_pending(conn, batch_index=1, run_uuid="live")
        await BatchQueue.update_status(conn, batch_id=done, job_state="succeeded", attempt=1)

        assert await self._run(conn) == []

    @pytest.mark.parametrize(
        "head_state, queued_schema_id, expect_stranded",
        [("succeeded", "schema-1", False), ("succeeded", "schema-2", True), ("failed", "schema-1", True)],
    )
    @pytest.mark.asyncio
    async def test_progress_anywhere_in_group_spares_runs_queued_behind_it(
        self, conn, head_state: str, queued_schema_id: str, expect_stranded: bool
    ):
        await self._stale_pending(conn, batch_index=0, run_uuid="head", job_id="job-head")
        done = await self._stale_pending(conn, batch_index=1, run_uuid="head", job_id="job-head")
        await BatchQueue.update_status(conn, batch_id=done, job_state=head_state, attempt=1)
        await self._stale_pending(conn, run_uuid="queued", job_id="job-queued", schema_id=queued_schema_id)

        refs = await self._run(conn)

        assert [ref.run_uuid for ref in refs] == (["queued"] if expect_stranded else [])

    @pytest.mark.asyncio
    async def test_excludes_run_with_failed_batch(self, conn):
        # A failed batch is the failed-run reconcile's job; this sweep must not double-handle it.
        failed = await self._stale_pending(conn, batch_index=0, run_uuid="had-failure")
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await self._stale_pending(conn, batch_index=1, run_uuid="had-failure")

        assert await self._run(conn) == []

    @pytest.mark.asyncio
    async def test_excludes_fresh_run_within_threshold(self, conn):
        # Normal backlog waiting to be claimed — younger than the threshold, not abandoned.
        await _insert_batch(conn, run_uuid="fresh")

        assert await self._run(conn) == []

    @pytest.mark.asyncio
    async def test_failed_run_gate_probes_the_run_gate_index(self, conn):
        # The gate must stay one sb_run_gate_idx probe per candidate run. If the
        # OFFSET 0 fence is dropped, the planner flattens it into a hash anti-join
        # whose hash side is every failed batch in the pruning window, and the
        # sweep degrades with failure-storm size instead of candidate count.
        from products.warehouse_sources_queue.backend.core.jobs_db import _stranded_candidate_runs_sql

        # Seed a storm-shaped table and analyze, so the index pin is
        # deterministic. With one row the planner rates the two partial indexes
        # that cover the failed probe as a tie (CI saw sb_failed_changed_idx win
        # in some runs), and statistics outside this test's control break that
        # tie. Failed batches spread across many run_uuids is the shape
        # sb_run_gate_idx exists for, and with real statistics it is always
        # cheaper than the state_changed_at scan.
        await conn.execute(f"""
            INSERT INTO {BATCH_TABLE} (
                team_id, schema_id, source_id, job_id, run_uuid, batch_index,
                s3_path, row_count, byte_size, is_final_batch, sync_type,
                resource_name, latest_state, state_changed_at
            )
            SELECT 1, 'schema-1', 'source-1', 'job-1', 'gate-seed-run-' || (g % 500), g,
                   's3://bucket/path', 100, 1024, false, 'full_refresh', 'test_resource',
                   'failed', now() - (g || ' seconds')::interval
            FROM generate_series(1, 2500) g
        """)
        await conn.execute(f"ANALYZE {BATCH_TABLE}")
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute(
                "EXPLAIN (FORMAT TEXT) " + _stranded_candidate_runs_sql(),
                {"stale": self.STALE, "limit": 100},
            )
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")
        # The fence must keep the failed-run gate a per-run SubPlan probing the
        # run-gate index. Asserting "no Hash Anti Join anywhere" instead is flaky:
        # the UNFENCED lease gate may legitimately plan as a hash anti-join, and a
        # flattened failed-gate can still show sb_run_gate_idx (as its hash build).
        # sb_failed_changed_idx is not an acceptable substitute: without a leading
        # condition it scans every failed batch in the window per candidate run,
        # which is the quadratic blowup this assertion exists to prevent.
        assert "sb_run_gate_idx" in plan
        assert "SubPlan" in plan

    @pytest.mark.asyncio
    async def test_candidate_scan_can_use_the_partial_state_indexes(self, conn):
        # Each arm of the candidate scan must match a partial index. A single IN list
        # over the four non-terminal states matches none, and the planner seq-scans
        # every retained partition on each sweep.
        from products.warehouse_sources_queue.backend.core.jobs_db import _stranded_candidate_runs_sql

        await self._stale_pending(conn, batch_index=0, run_uuid="claimable")
        executing = await self._stale_pending(conn, batch_index=1, run_uuid="busy")
        await BatchQueue.update_status(conn, batch_id=executing, job_state="executing", attempt=1)
        await conn.execute(f"ANALYZE {BATCH_TABLE}")
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute(
                "EXPLAIN (FORMAT TEXT) " + _stranded_candidate_runs_sql(),
                {"stale": self.STALE, "limit": 100},
            )
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")

        assert "sb_claimable_idx" in plan
        assert "sb_schema_busy_idx" in plan


@pytest.mark.django_db(transaction=True)
class TestReconcileAbandonedRuns:
    CONSUMER_MOD = (
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer"
    )

    @pytest.mark.asyncio
    async def test_reconcile_fails_abandoned_run_and_finalizes(self, conn):
        # End-to-end through the public reconcile: an abandoned run (pending batches, no failed batch,
        # no live lease, no loader progress past the staleness threshold) gets its queue batches failed,
        # its job finalized, and its lock released. Guards the wiring and the fail-batches-first ordering.
        for i in range(2):
            bid = await _insert_batch(
                conn, batch_index=i, run_uuid="abandoned", job_id="job-ab", metadata={"workflow_run_id": "wf-ab"}
            )
            await conn.execute(
                f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '7 hours' WHERE id = %s", (bid,)
            )

        adapter = DeltaBatchConsumerAdapter()
        with (
            patch(f"{self.CONSUMER_MOD}.mark_job_failed_if_not_terminal", return_value=True) as mock_fail_job,
            patch(f"{self.CONSUMER_MOD}.release_v3_pipeline_lock", return_value=True) as mock_release,
        ):
            await adapter.reconcile_failed_runs(conn, grace_seconds=120, lookback_seconds=86400, limit=100)

        rows = await (
            await conn.execute(
                f"SELECT latest_state FROM {BATCH_TABLE} WHERE run_uuid = 'abandoned' ORDER BY batch_index"
            )
        ).fetchall()
        assert [r[0] for r in rows] == ["failed", "failed"]
        mock_fail_job.assert_called_once()
        assert mock_fail_job.call_args.kwargs["job_id"] == "job-ab"
        mock_release.assert_called_once()
        assert mock_release.call_args.kwargs["token"] == "wf-ab"


@pytest.mark.django_db(transaction=True)
class TestAgedOutRuns:
    CONSUMER_MOD = TestReconcileAbandonedRuns.CONSUMER_MOD

    async def _insert_aged(
        self, conn: psycopg.AsyncConnection[Any], *, state: str = "pending", age: str = "7 days", **overrides: Any
    ) -> str:
        bid = await _insert_batch(conn, **overrides)
        if state != "pending":
            await BatchQueue.update_status(conn, batch_id=bid, job_state=state, attempt=1)
        await conn.execute(f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '{age}' WHERE id = %s", (bid,))
        return bid

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state,age,expected",
        [
            ("pending", "7 days", ["run-1"]),
            ("waiting_retry", "7 days", ["run-1"]),
            # Still inside the claim window, so a consumer can still load it.
            ("pending", "6 days", []),
            ("waiting_retry", "6 days", []),
            # The stale-executing sweep and the failed-run reconcile own these states.
            ("executing", "7 days", []),
            ("failed", "7 days", []),
            ("succeeded", "7 days", []),
        ],
    )
    async def test_finds_runs_with_a_batch_no_claim_can_reach(self, conn, state, age, expected):
        await self._insert_aged(conn, state=state, age=age, batch_index=0, metadata={"workflow_run_id": "wf-1"})
        await _insert_batch(conn, batch_index=1)

        refs = await BatchQueue.get_aged_out_runs(conn, limit=10)

        assert [r.run_uuid for r in refs] == expected
        if expected:
            ref = refs[0]
            assert (ref.job_id, ref.workflow_run_id, ref.first_aged_out_batch_index, ref.aged_out_batches) == (
                "job-1",
                "wf-1",
                0,
                1,
            )

    @pytest.mark.asyncio
    async def test_leaves_runs_with_a_failed_batch_to_the_failed_run_reconcile(self, conn):
        await self._insert_aged(conn, batch_index=0)
        failed = await _insert_batch(conn, batch_index=1)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)

        assert await BatchQueue.get_aged_out_runs(conn, limit=10) == []

    @pytest.mark.asyncio
    async def test_oldest_run_first_so_the_limit_cannot_starve_the_backlog(self, conn):
        for run_uuid, age in (("run-new", "7 days"), ("run-old", "9 days"), ("run-mid", "8 days")):
            await self._insert_aged(conn, age=age, run_uuid=run_uuid)

        refs = await BatchQueue.get_aged_out_runs(conn, limit=2)

        assert [r.run_uuid for r in refs] == ["run-old", "run-mid"]

    @pytest.mark.asyncio
    async def test_candidate_scan_can_use_the_claimable_index(self, conn):
        from products.warehouse_sources_queue.backend.core.jobs_db import _aged_out_candidate_runs_sql

        await self._insert_aged(conn)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute("EXPLAIN (FORMAT TEXT) " + _aged_out_candidate_runs_sql(), {"limit": 100})
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")

        assert "sb_claimable_idx" in plan

    @pytest.mark.asyncio
    async def test_reconcile_fails_the_run_so_its_later_batches_never_load(self, conn):
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer import (
            AGED_OUT_RUN_ERROR,
        )

        # A long serialized run: batch 0 aged out while the loader worked other groups, and the
        # final batch is still fresh enough to claim. Loading it would complete the job.
        metadata = {"workflow_run_id": "wf-long"}
        await self._insert_aged(conn, batch_index=0, run_uuid="run-long", job_id="job-long", metadata=metadata)
        await _insert_batch(
            conn, batch_index=1, run_uuid="run-long", job_id="job-long", metadata=metadata, is_final_batch=True
        )
        await _insert_batch(conn, run_uuid="run-other", job_id="job-other", schema_id="schema-2")

        adapter = DeltaBatchConsumerAdapter()
        with (
            patch(f"{self.CONSUMER_MOD}.mark_job_failed_if_not_terminal", return_value=True) as mock_fail_job,
            patch(f"{self.CONSUMER_MOD}.release_v3_pipeline_lock", return_value=True) as mock_release,
        ):
            await adapter.reconcile_failed_runs(conn, grace_seconds=120, lookback_seconds=86400, limit=100)

        rows = await (
            await conn.execute(
                f"SELECT latest_state FROM {BATCH_TABLE} WHERE run_uuid = 'run-long' ORDER BY batch_index"
            )
        ).fetchall()
        assert [r[0] for r in rows] == ["failed", "failed"]
        mock_fail_job.assert_called_once_with(job_id="job-long", team_id=1, error=AGED_OUT_RUN_ERROR)
        mock_release.assert_called_once_with(team_id=1, schema_id="schema-1", token="wf-long")

        claimed = await _claim(conn, limit=10)
        assert [b.run_uuid for b in claimed] == ["run-other"]
        await _release(conn, batches=claimed)


@pytest.mark.django_db(transaction=True)
class TestUnfinishedEarlierBatchesSync:
    @pytest.fixture(autouse=True)
    def _fresh_pool(self):
        _SYNC_POOLS.clear()
        yield
        for pool in _SYNC_POOLS.values():
            for pooled in pool._idle:
                pooled.close()
        _SYNC_POOLS.clear()

    def _check(self, db_url: str, *, before_batch_index: int = 3, run_uuid: str = "run-1"):
        return BatchQueue.get_unfinished_earlier_batches_sync(
            db_url,
            team_id=1,
            schema_id="schema-1",
            run_uuid=run_uuid,
            before_batch_index=before_batch_index,
            connect_timeout_seconds=5,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "earlier_states,expected_count,expected_first,expected_states",
        [
            (["succeeded", "succeeded", "succeeded"], 0, None, ()),
            # An aged-out batch never moves past 'pending'.
            (["succeeded", "pending", "succeeded"], 1, 1, ("pending",)),
            (["failed", "succeeded", "waiting_retry"], 2, 0, ("failed", "waiting_retry")),
            (["succeeded", "succeeded", "executing"], 1, 2, ("executing",)),
            # A lane leaves gaps in its batch indexes, and a gap is not a missing batch.
            (["succeeded", None, "succeeded"], 0, None, ()),
        ],
    )
    async def test_reports_earlier_batches_that_did_not_succeed(
        self, conn, _db_url, earlier_states, expected_count, expected_first, expected_states
    ):
        for index, state in enumerate(earlier_states):
            if state is None:
                continue
            bid = await _insert_batch(conn, batch_index=index)
            if state != "pending":
                await BatchQueue.update_status(conn, batch_id=bid, job_state=state, attempt=1)
        # The batches of the write being completed are still executing, and must not count.
        final = await _insert_batch(conn, batch_index=3, is_final_batch=True)
        await BatchQueue.update_status(conn, batch_id=final, job_state="executing", attempt=1)

        unfinished = self._check(_db_url)

        assert (unfinished.count, unfinished.first_batch_index, unfinished.states) == (
            expected_count,
            expected_first,
            expected_states,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "other",
        [
            {"run_uuid": "run-2"},
            {"schema_id": "schema-2"},
            {"team_id": 2},
        ],
    )
    async def test_ignores_batches_of_other_runs_and_groups(self, conn, _db_url, other):
        await _insert_batch(conn, batch_index=0, **other)

        assert self._check(_db_url).count == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "states,expected_count",
        [
            (["succeeded", "succeeded"], 0),
            (["succeeded", "failed"], 1),
            (["pending", "succeeded"], 1),
        ],
    )
    async def test_reports_the_batches_of_continued_jobs_that_did_not_succeed(
        self, conn, _db_url, states, expected_count
    ):
        for index, state in enumerate(states):
            bid = await _insert_batch(conn, batch_index=index, job_id="job-stopped", run_uuid="run-stopped-a1")
            if state != "pending":
                await BatchQueue.update_status(conn, batch_id=bid, job_state=state, attempt=1)
        await _insert_batch(conn, batch_index=0, job_id="job-other", run_uuid="run-other-a1")
        await _insert_batch(conn, batch_index=0, job_id="job-stopped", run_uuid="run-stopped-a1", schema_id="schema-2")

        unfinished = BatchQueue.get_unfinished_batches_of_jobs_sync(
            _db_url, team_id=1, schema_id="schema-1", job_ids=["job-stopped"], connect_timeout_seconds=5
        )

        assert unfinished.count == expected_count

    @pytest.mark.asyncio
    async def test_reports_the_aged_out_batch_that_the_claim_skipped(self, conn, _db_url):
        # The run gates do not read an aged-out 'pending' batch, so the claim hands out the final
        # batch of its run. The completion check must still see the aged batch.
        aged = await _insert_batch(conn, batch_index=0)
        await conn.execute(f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '7 days' WHERE id = %s", (aged,))
        await _insert_batch(conn, batch_index=1, is_final_batch=True)

        claimed = await _claim(conn)
        try:
            assert [b.batch_index for b in claimed] == [1]
            unfinished = self._check(_db_url, before_batch_index=1)
        finally:
            await _release(conn, batches=claimed)

        assert (unfinished.count, unfinished.first_batch_index, unfinished.states) == (1, 0, ("pending",))

    @pytest.mark.asyncio
    async def test_gives_up_at_its_statement_timeout(self, conn, conn_b, _db_url):
        await _insert_batch(conn, batch_index=0)
        # A lock that the check must wait for stands in for partition DDL on the queue DB.
        async with conn_b.transaction():
            await conn_b.execute(f"LOCK TABLE {BATCH_TABLE} IN ACCESS EXCLUSIVE MODE")
            with pytest.raises(psycopg.errors.QueryCanceled):
                BatchQueue.get_unfinished_earlier_batches_sync(
                    _db_url,
                    team_id=1,
                    schema_id="schema-1",
                    run_uuid="run-1",
                    before_batch_index=3,
                    connect_timeout_seconds=5,
                    statement_timeout_ms=50,
                )

        # A canceled check leaves the pooled connection usable.
        assert self._check(_db_url).count == 1


@pytest.mark.django_db(transaction=True)
class TestLoadedPrefixSync:
    @pytest.fixture(autouse=True)
    def _fresh_pool(self):
        _SYNC_POOLS.clear()
        yield
        for pool in _SYNC_POOLS.values():
            for pooled in pool._idle:
                pooled.close()
        _SYNC_POOLS.clear()

    @staticmethod
    def _cursor(index: int) -> dict[str, Any]:
        return {"field": "id", "value": index * 10, "job_rows_synced": index}

    async def _insert_run(self, conn: psycopg.AsyncConnection[Any], states: list[str | None]) -> None:
        for index, state in enumerate(states):
            if state is None:
                continue
            bid = await _insert_batch(conn, batch_index=index, metadata={LOADED_PREFIX_CURSOR_KEY: self._cursor(index)})
            if state != "pending":
                await BatchQueue.update_status(conn, batch_id=bid, job_state=state, attempt=1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "states,first,last,expected_complete",
        [
            (["executing"], 0, 0, True),
            (["succeeded", "succeeded", "executing"], 2, 2, True),
            # A coalesced write of batches 2 and 3.
            (["succeeded", "succeeded", "executing", "executing"], 2, 3, True),
            # Batch 1 aged out or waits for a retry while batch 2 loaded out of order.
            (["succeeded", "pending", "executing"], 2, 2, False),
            (["succeeded", "waiting_retry", "executing"], 2, 2, False),
            # A newer run superseded the rest of this run.
            (["succeeded", "failed", "executing"], 2, 2, False),
            # Batch 1 is gone, for example with a dropped partition.
            (["succeeded", None, "executing"], 2, 2, False),
        ],
    )
    async def test_a_prefix_is_complete_only_when_every_earlier_batch_succeeded(
        self, conn, _db_url, states, first, last, expected_complete
    ):
        await self._insert_run(conn, states)
        await _insert_batch(conn, run_uuid="run-other", batch_index=1)

        prefix = BatchQueue.get_loaded_prefix_sync(
            _db_url,
            team_id=1,
            schema_id="schema-1",
            run_uuid="run-1",
            first_batch_index=first,
            last_batch_index=last,
            connect_timeout_seconds=5,
        )

        assert prefix == LoadedPrefix(is_complete=expected_complete, cursor=self._cursor(last))

    @pytest.mark.asyncio
    async def test_a_batch_without_the_key_has_no_cursor(self, conn, _db_url):
        await _insert_batch(conn, batch_index=0)

        prefix = BatchQueue.get_loaded_prefix_sync(
            _db_url,
            team_id=1,
            schema_id="schema-1",
            run_uuid="run-1",
            first_batch_index=0,
            last_batch_index=0,
            connect_timeout_seconds=5,
        )

        assert prefix == LoadedPrefix(is_complete=True, cursor=None)


@pytest.mark.django_db(transaction=True)
class TestClaimWindowSkipsForeignLeasedGroups:
    @pytest.mark.asyncio
    async def test_foreign_leased_group_does_not_occupy_the_window(self, conn, conn_b):
        # Two claimable groups; A is older so it sits at the head of the window.
        await _insert_batch(conn, team_id=1, schema_id="schema-A", job_id="job-A", run_uuid="run-A")
        await _insert_batch(conn, team_id=2, schema_id="schema-B", job_id="job-B", run_uuid="run-B")

        got_b = await _claim(conn_b, owner=OWNER_B, limit=1)
        assert [b.schema_id for b in got_b] == ["schema-A"]

        # OWNER_A polls with a window of 1. If foreign-leased groups occupied window
        # slots (the pre-fix behavior), group A would fill the window, its lease claim
        # would fail, and OWNER_A would get nothing while group B sat claimable —
        # window starvation. The fix hands the slot to group B instead.
        got_a = await _claim(conn, owner=OWNER_A, limit=1)
        assert [b.schema_id for b in got_a] == ["schema-B"]

        # A holder's own live lease keeps its group claimable (group continuation).
        got_b_again = await _claim(conn_b, owner=OWNER_B, limit=2)
        assert "schema-A" in {b.schema_id for b in got_b_again}

        # Expired foreign leases stop shielding the group.
        await conn.execute(f"UPDATE {LEASE_TABLE} SET expires_at = now() - interval '1 second'")
        got_a_after_expiry = await _claim(conn, owner=OWNER_A, limit=2)
        assert "schema-A" in {b.schema_id for b in got_a_after_expiry}


@pytest.mark.django_db(transaction=True)
class TestCountBatchesForRun:
    @pytest.mark.asyncio
    async def test_counts_unclaimed_batches_and_zero_when_none(self, conn, _db_url):
        # Freshly inserted batches have no status row until the loader claims them. The count
        # must still see them: it exists so the CDC orphan reconciler can tell a run that
        # enqueued nothing (safe to fail) from one whose batches are merely unclaimed (a
        # status-view JOIN would report the latter as zero and strand a late load).
        await _insert_batch(conn, job_id="job-A", batch_index=0)
        await _insert_batch(conn, job_id="job-A", batch_index=1)
        await _insert_batch(conn, job_id="job-B", batch_index=0)

        with psycopg.Connection.connect(_db_url, autocommit=True) as sync_conn:
            assert BatchQueue.count_batches_for_run(sync_conn, job_id="job-A") == 2
            assert BatchQueue.count_batches_for_run(sync_conn, job_id="job-B") == 1
            assert BatchQueue.count_batches_for_run(sync_conn, job_id="job-missing") == 0


class _BatchState(NamedTuple):
    state: str
    attempt: int
    changed_at: Any


async def _batch_state(conn: psycopg.AsyncConnection[Any], batch_id: str) -> _BatchState:
    cur = await conn.execute(
        f"SELECT latest_state, latest_attempt, state_changed_at FROM {BATCH_TABLE} WHERE id = %s",
        (batch_id,),
    )
    row = await cur.fetchone()
    assert row is not None
    return _BatchState(row[0], row[1], row[2])


@pytest.mark.django_db(transaction=True)
class TestStateDualWrite:
    """The denormalized columns must always mirror the latest status row — the
    A2 claim path reads only the columns, so silent drift breaks claiming."""

    @pytest.mark.parametrize(
        "sequence,expected_state,expected_attempt",
        [
            ([("executing", 1)], "executing", 1),
            ([("executing", 1), ("succeeded", 1)], "succeeded", 1),
            ([("executing", 1), ("waiting_retry", 1), ("executing", 2), ("failed", 2)], "failed", 2),
        ],
    )
    @pytest.mark.asyncio
    async def test_update_status_mirrors_latest_into_columns(self, conn, sequence, expected_state, expected_attempt):
        bid = await _insert_batch(conn)
        state, attempt, changed = await _batch_state(conn, bid)
        assert (state, attempt, changed) == ("pending", 0, None)

        for job_state, attempt_n in sequence:
            await BatchQueue.update_status(conn, batch_id=bid, job_state=job_state, attempt=attempt_n)

        state, attempt, changed = await _batch_state(conn, bid)
        assert (state, attempt) == (expected_state, expected_attempt)
        assert changed is not None

    @pytest.mark.asyncio
    async def test_update_status_with_batch_created_at_matches_row(self, conn):
        bid = await _insert_batch(conn)
        cur = await conn.execute(f"SELECT created_at FROM {BATCH_TABLE} WHERE id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None

        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1, batch_created_at=row[0])

        state, attempt, _ = await _batch_state(conn, bid)
        assert (state, attempt) == ("executing", 1)

    @pytest.mark.asyncio
    async def test_heartbeat_reinsert_does_not_touch_the_columns(self, conn):
        # Heartbeats re-insert 'executing' every ~100s; if they updated the batch
        # heap the columns would churn/bloat exactly when the fleet is busiest.
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
        _, _, first_changed = await _batch_state(conn, bid)

        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)

        _, _, second_changed = await _batch_state(conn, bid)
        assert second_changed == first_changed
        cur = await conn.execute(f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None and row[0] == 2  # the log still grows

    @pytest.mark.asyncio
    async def test_fail_run_fails_columns_of_pending_batches_only(self, conn):
        pending = await _insert_batch(conn, batch_index=0, run_uuid="run-dw")
        done = await _insert_batch(conn, batch_index=1, run_uuid="run-dw")
        await BatchQueue.update_status(conn, batch_id=done, job_state="succeeded", attempt=1)

        failed = await BatchQueue.fail_run(conn, run_uuid="run-dw", team_id=1, schema_id="schema-1", reason="boom")

        assert failed == 1
        assert (await _batch_state(conn, pending))[0] == "failed"
        assert (await _batch_state(conn, done))[0] == "succeeded"

    @pytest.mark.asyncio
    async def test_supersede_fails_columns_of_older_runs(self, conn, sync_conn):
        # The old run was never claimed, so superseding it loses no load progress.
        old = await _insert_batch(conn, run_uuid="run-old", job_id="job-dw")
        current = await _insert_batch(conn, run_uuid="run-new", job_id="job-dw")

        superseded = BatchQueue.supersede_other_runs(sync_conn, job_id="job-dw", current_run_uuid="run-new")

        assert superseded == 1
        assert (await _batch_state(conn, old))[0] == "failed"
        assert (await _batch_state(conn, current))[0] == "pending"

    @pytest.mark.parametrize(
        "job_state,age_seconds,expect_spared",
        [
            ("executing", 60, True),
            ("succeeded", 60, True),
            ("waiting_retry", 60, True),
            ("executing", TAKEOVER_STALE_THRESHOLD_SECONDS + 60, False),
            ("failed", 60, False),
        ],
    )
    @pytest.mark.asyncio
    async def test_supersede_spares_runs_with_recent_loader_progress(
        self, conn, sync_conn, job_state, age_seconds, expect_spared
    ):
        # Regression guard for the timer-fired supersede storm: a run the loader is
        # actively draining must not be failed by a newer attempt's first batch.
        signal = await _insert_batch(conn, batch_index=0, run_uuid="run-old", job_id="job-dw")
        sibling = await _insert_batch(conn, batch_index=1, run_uuid="run-old", job_id="job-dw")
        current = await _insert_batch(conn, batch_index=0, run_uuid="run-new", job_id="job-dw")
        await _write_backdated_status(conn, batch_id=signal, job_state=job_state, age_seconds=age_seconds)

        superseded = BatchQueue.supersede_other_runs(sync_conn, job_id="job-dw", current_run_uuid="run-new")

        if expect_spared:
            assert superseded == 0
            assert (await _batch_state(conn, sibling))[0] == "pending"
        else:
            assert superseded > 0
            assert (await _batch_state(conn, sibling))[0] == "failed"
        assert (await _batch_state(conn, current))[0] == "pending"

    @pytest.mark.parametrize("spare,expected_state", [(True, "pending"), (False, "failed")])
    @pytest.mark.asyncio
    async def test_supersede_can_drop_the_progress_guard(self, conn, sync_conn, spare, expected_state):
        # A fresh full_refresh overwrites the table on its batch 0, so an older run's loaded rows
        # are discarded no matter what. Sparing it there only leaves its batches draining through
        # the serial per-(team, schema) gate to write data that is already gone.
        signal = await _insert_batch(conn, batch_index=0, run_uuid="run-old", job_id="job-dw")
        sibling = await _insert_batch(conn, batch_index=1, run_uuid="run-old", job_id="job-dw")
        current = await _insert_batch(conn, batch_index=0, run_uuid="run-new", job_id="job-dw")
        await _write_backdated_status(conn, batch_id=signal, job_state="succeeded", age_seconds=60)

        superseded = BatchQueue.supersede_other_runs(
            sync_conn, job_id="job-dw", current_run_uuid="run-new", spare_runs_with_progress=spare
        )

        assert (superseded == 0) is spare
        assert (await _batch_state(conn, sibling))[0] == expected_state
        assert (await _batch_state(conn, current))[0] == "pending"

    @pytest.mark.asyncio
    async def test_supersede_judges_progress_per_run(self, conn, sync_conn):
        # One live run must not shield a stalled sibling run of the same job.
        live = await _insert_batch(conn, batch_index=0, run_uuid="run-live", job_id="job-dw")
        stalled = await _insert_batch(conn, batch_index=0, run_uuid="run-stalled", job_id="job-dw")
        await _insert_batch(conn, batch_index=0, run_uuid="run-new", job_id="job-dw")
        await _write_backdated_status(conn, batch_id=live, job_state="executing", age_seconds=60)

        superseded = BatchQueue.supersede_other_runs(sync_conn, job_id="job-dw", current_run_uuid="run-new")

        assert superseded == 1
        assert (await _batch_state(conn, live))[0] == "executing"
        assert (await _batch_state(conn, stalled))[0] == "failed"

    @pytest.mark.asyncio
    async def test_fail_batches_for_job_fails_columns_across_runs(self, conn, sync_conn):
        # The takeover path writes through this site; drift here leaves stale
        # claimable columns exactly when a job was force-failed.
        first = await _insert_batch(conn, batch_index=0, run_uuid="run-tk1", job_id="job-tk")
        second = await _insert_batch(conn, batch_index=1, run_uuid="run-tk2", job_id="job-tk")

        failed = BatchQueue.fail_batches_for_job_sync(sync_conn, job_id="job-tk", reason="takeover")

        assert failed == 2
        assert (await _batch_state(conn, first))[0] == "failed"
        assert (await _batch_state(conn, second))[0] == "failed"


@pytest.mark.django_db(transaction=True)
class TestUpdateStatusUnlessFailed:
    """'failed' must be absorbing: a consumer's newer executing/succeeded rows
    would otherwise win the monotonic dual-write over a fail_run."""

    @pytest.mark.parametrize("job_state", ["executing", "succeeded", "waiting_retry"])
    @pytest.mark.asyncio
    async def test_refuses_lifecycle_writes_over_failed(self, conn, job_state):
        bid = await _insert_batch(conn, run_uuid="run-guard")
        await BatchQueue.fail_run(conn, run_uuid="run-guard", team_id=1, schema_id="schema-1", reason="cancelled")

        written = await BatchQueue.update_status_unless_failed(
            conn,
            batch_id=bid,
            job_state=job_state,
            attempt=1,
            supersedable_failed_error=LOCK_TAKEOVER_LATEST_ERROR,
        )

        assert written is False
        assert (await _batch_state(conn, bid))[0] == "failed"
        cur = await conn.execute(f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None and row[0] == 1  # only fail_run's row; nothing appended over it

    @pytest.mark.asyncio
    async def test_normal_lifecycle_writes_pass_and_dual_write(self, conn):
        bid = await _insert_batch(conn)
        cur = await conn.execute(f"SELECT created_at FROM {BATCH_TABLE} WHERE id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None

        assert await BatchQueue.update_status_unless_failed(conn, batch_id=bid, job_state="executing", attempt=1)
        assert await BatchQueue.update_status_unless_failed(
            conn, batch_id=bid, job_state="succeeded", attempt=1, batch_created_at=row[0]
        )

        state, attempt, _ = await _batch_state(conn, bid)
        assert (state, attempt) == ("succeeded", 1)

    @pytest.mark.asyncio
    async def test_takeover_failed_batch_stays_supersedable(self, conn, sync_conn):
        # Takeover deliberately lets an in-flight consumer finish: only its exact
        # sentinel error stays writable (twin of the _is_job_dead exemption).
        bid = await _insert_batch(conn, job_id="job-tko")
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
        BatchQueue.fail_batches_for_job_sync(sync_conn, job_id="job-tko", reason=LOCK_TAKEOVER_LATEST_ERROR)

        written = await BatchQueue.update_status_unless_failed(
            conn,
            batch_id=bid,
            job_state="succeeded",
            attempt=1,
            supersedable_failed_error=LOCK_TAKEOVER_LATEST_ERROR,
        )

        assert written is True
        assert (await _batch_state(conn, bid))[0] == "succeeded"

    @pytest.mark.asyncio
    async def test_heartbeat_reinsert_reports_written_not_refused(self, conn):
        # A heartbeat re-insert (designed 0-row column no-op) must not read as a
        # refusal, or every long batch would be abandoned mid-apply.
        bid = await _insert_batch(conn)
        assert await BatchQueue.update_status_unless_failed(conn, batch_id=bid, job_state="executing", attempt=1)

        assert await BatchQueue.update_status_unless_failed(conn, batch_id=bid, job_state="executing", attempt=1)

        cur = await conn.execute(f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None and row[0] == 2  # the log still grows

    @pytest.mark.parametrize(
        "expected_kind,requeue_lands",
        [("stale", False), ("current", True), ("omitted", True)],
    )
    @pytest.mark.asyncio
    async def test_cas_requeue_yields_to_states_written_after_the_read(self, conn, expected_kind, requeue_lands):
        # The recovery-sweep race: the sweep reads an executing batch, the owner
        # completes it, then the sweep re-queues off its now-stale read. The CAS
        # rides the FOR UPDATE OF b target, so a stale read writes nothing at all.
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120, attempt=1)
        _, _, observed = await _batch_state(conn, bid)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="succeeded", attempt=1)
        _, _, current = await _batch_state(conn, bid)

        cas_kwargs: dict[str, Any] = {}
        if expected_kind == "stale":
            cas_kwargs["expected_state_changed_at"] = observed
        elif expected_kind == "current":
            cas_kwargs["expected_state_changed_at"] = current
        landed = await BatchQueue.update_status_unless_failed(
            conn, batch_id=bid, job_state="waiting_retry", attempt=1, **cas_kwargs
        )

        state, _, _ = await _batch_state(conn, bid)
        if requeue_lands:
            assert (landed, state) == (True, "waiting_retry")
        else:
            assert (landed, state) == (False, "succeeded")
            cur = await conn.execute(f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s", (bid,))
            row = await cur.fetchone()
            assert row is not None and row[0] == 2, "a CAS miss must not even append a status row"

    @pytest.mark.asyncio
    async def test_cas_armed_against_null_observation_still_yields(self, conn):
        # state_changed_at is nullable, so the stale scan can observe None. Passing
        # None must arm the CAS (not fall through to an unconditional write): a write
        # that landed after the read still has to lose.
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
        await conn.execute(f"UPDATE {BATCH_TABLE} SET state_changed_at = NULL WHERE id = %s", (bid,))
        await BatchQueue.update_status(conn, batch_id=bid, job_state="succeeded", attempt=1)

        landed = await BatchQueue.update_status_unless_failed(
            conn, batch_id=bid, job_state="waiting_retry", attempt=1, expected_state_changed_at=None
        )

        state, _, _ = await _batch_state(conn, bid)
        assert (landed, state) == (False, "succeeded")
        cur = await conn.execute(f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None and row[0] == 2, "a CAS miss against a null observation must not append a status row"

    @pytest.mark.asyncio
    async def test_requeue_appends_no_status_when_owner_commits_mid_write(self, conn, conn_b, _db_url):
        # True concurrency: the owner's completion commits *while* the CAS requeue is
        # already running. The requeue's target rides FOR UPDATE OF b, so it blocks on
        # the owner's row lock and re-reads the moved state — appending no stray status.
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120, attempt=1)
        _, _, observed = await _batch_state(conn, bid)

        async with await psycopg.AsyncConnection.connect(_db_url, autocommit=False) as owner_conn:
            async with owner_conn.transaction():
                # Owner completes the batch but holds the row lock (uncommitted).
                await owner_conn.execute(
                    build_status_dual_write_sql(with_batch_created_at=False),
                    {"batch_id": bid, "job_state": "succeeded", "attempt": 1, "error_response": None},
                )
                requeue = asyncio.create_task(
                    BatchQueue.update_status_unless_failed(
                        conn,
                        batch_id=bid,
                        job_state="waiting_retry",
                        attempt=1,
                        expected_state_changed_at=observed,
                    )
                )
                await _wait_until_a_backend_blocks_on_lock(conn_b)
            # Leaving the transaction commits the owner's succeeded write.
            landed = await requeue

        state, _, _ = await _batch_state(conn, bid)
        assert (landed, state) == (False, "succeeded")
        cur = await conn.execute(
            f"SELECT count(*) FROM {STATUS_TABLE} WHERE batch_id = %s AND job_state = 'waiting_retry'", (bid,)
        )
        row = await cur.fetchone()
        assert row is not None and row[0] == 0, "a requeue that loses the race must leave no waiting_retry status row"


@pytest.mark.django_db(transaction=True)
class TestClaimGates:
    """Every claim gate exercised in one scenario; a predicate edit that breaks
    a gate shows up as a wrong claim set here."""

    async def _seed_rich_scenario(self, conn) -> None:
        # Claimable: fresh pending batches on two teams.
        await _insert_batch(conn, team_id=1, schema_id="s-a", run_uuid="run-a", batch_index=0)
        await _insert_batch(conn, team_id=1, schema_id="s-a", run_uuid="run-a", batch_index=1)
        await _insert_batch(conn, team_id=2, schema_id="s-b", run_uuid="run-b", batch_index=0)
        # Terminal: succeeded batch must not appear.
        done = await _insert_batch(conn, team_id=3, schema_id="s-c", run_uuid="run-c", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=done, job_state="succeeded", attempt=1)
        # Failed run: sibling pending batch must be excluded.
        failed = await _insert_batch(conn, team_id=4, schema_id="s-d", run_uuid="run-d", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, team_id=4, schema_id="s-d", run_uuid="run-d", batch_index=1)
        # Busy schema: executing batch gates its sibling run.
        busy = await _insert_batch(conn, team_id=5, schema_id="s-e", run_uuid="run-e1", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=busy, job_state="executing", attempt=1)
        await _insert_batch(conn, team_id=5, schema_id="s-e", run_uuid="run-e2", batch_index=0)
        # waiting_retry with backoff already elapsed (backoff=0 in the claim call).
        retry = await _insert_batch(conn, team_id=6, schema_id="s-f", run_uuid="run-f", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=retry, job_state="waiting_retry", attempt=1)
        # 'waiting' latest state is not claimable.
        waiting = await _insert_batch(conn, team_id=7, schema_id="s-g", run_uuid="run-g", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=waiting, job_state="waiting", attempt=0)

    @pytest.mark.asyncio
    async def test_claim_applies_every_gate_at_once(self, conn):
        await self._seed_rich_scenario(conn)

        claimed = await BatchQueue.get_unprocessed_and_lock(conn, owner_token=OWNER_A, limit=50)

        # run-a (2) + run-b (1) + run-f retry (1); failed-run siblings, busy-schema
        # runs, 'waiting', and terminal batches are all excluded.
        assert sorted((b.run_uuid, b.batch_index) for b in claimed) == [
            ("run-a", 0),
            ("run-a", 1),
            ("run-b", 0),
            ("run-f", 0),
        ]

    @pytest.mark.parametrize(
        "batches,backoff,expected",
        [
            pytest.param(
                [(0, "waiting_retry", "s"), (1, "pending", "s"), (2, "pending", "s")],
                3600,
                [],
                id="earlier_retry_in_backoff_blocks_the_rest_of_the_run",
            ),
            pytest.param(
                [(0, "pending", "s"), (1, "waiting_retry", "s"), (2, "pending", "s")],
                3600,
                [0],
                id="retry_in_backoff_blocks_only_later_batches",
            ),
            pytest.param(
                [(0, "pending", "s"), (1, "pending", "s"), (2, "waiting_retry", "s")],
                3600,
                [0, 1],
                id="later_retry_in_backoff_does_not_block_earlier_batches",
            ),
            pytest.param(
                [(0, "waiting_retry", "s"), (1, "pending", "s"), (2, "pending", "s")],
                0,
                [0, 1, 2],
                id="retry_with_elapsed_backoff_is_claimed_with_its_siblings",
            ),
            pytest.param(
                [(0, "executing", "other"), (1, "pending", "s")],
                0,
                [],
                id="earlier_executing_batch_blocks_even_outside_the_busy_group",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_head_of_line_gate_blocks_only_batches_after_the_blocker(self, conn, batches, backoff, expected):
        for batch_index, state, schema_id in batches:
            bid = await _insert_batch(conn, run_uuid="run-hol", schema_id=schema_id, batch_index=batch_index)
            if state != "pending":
                await BatchQueue.update_status(conn, batch_id=bid, job_state=state, attempt=1)

        claimed = await _claim(conn, retry_backoff_base_seconds=backoff)

        assert sorted(b.batch_index for b in claimed) == expected
        await _release(conn, batches=claimed)

    @pytest.mark.asyncio
    async def test_run_gate_probes_once_per_run_not_once_per_batch(self, conn):
        # A per-batch gate probe that the planner answers from a non-partial
        # run_uuid index reads the whole run for every candidate, so a backlog
        # of long runs grows quadratically. One probe per run bounds it.
        for i in range(40):
            await _insert_batch(conn, run_uuid="long-run", schema_id="s-long", batch_index=i)
        await _insert_batch(conn, run_uuid="short-run", schema_id="s-short", batch_index=0)

        cur = await conn.execute(
            "EXPLAIN (ANALYZE, FORMAT JSON) WITH " + _claim_window_sql() + " SELECT * FROM narrow",
            {"backoff": 0, "owner": OWNER_A, "limit": 50, "team_cursor": 0},
        )
        row = await cur.fetchone()
        assert row is not None
        plan = row[0] if isinstance(row[0], list) else json.loads(row[0])

        def gate_loops(node: dict[str, Any]) -> list[int]:
            own = [node["Actual Loops"]] if str(node.get("Alias", "")).startswith("b_gate") else []
            return own + [loops for child in node.get("Plans", []) for loops in gate_loops(child)]

        loops = gate_loops(plan[0]["Plan"])
        assert loops, "the run gate must scan sourcebatch under the b_gate alias"
        assert max(loops) <= 2

    @pytest.mark.asyncio
    async def test_state_claim_candidates_can_use_the_claimable_index(self, conn):
        # The whole point of the state path is index-bound claiming; a predicate
        # edit that breaks the partial-index match silently reverts to O(retained).
        await _insert_batch(conn)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute(
                "EXPLAIN (FORMAT TEXT) " + _state_claim_candidates_sql() + " LIMIT 50",
                {"backoff": 0},
            )
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")
        assert "sb_claimable_idx" in plan

    @pytest.mark.asyncio
    async def test_job_scoped_queries_use_the_job_id_index(self, conn):
        # supersede_other_runs runs on every fresh run's first batch; without this
        # index each call seq-scans every retained partition.
        await _insert_batch(conn)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute(
                f"EXPLAIN (FORMAT TEXT) SELECT count(*) FROM {BATCH_TABLE} b "
                "WHERE b.created_at > now() - interval '14 days' AND b.job_id = %s",
                ["job-1"],
            )
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")
        assert "sb_job_id_idx" in plan


def _unbounded_claim_window_sql(sync_type_scope: str = "") -> str:
    # The claim window with no team window and no depth: every claimable batch
    # is a candidate. The bounded query must give the same claims while the
    # queue fits inside its bounds.
    return f"""
        claimable AS MATERIALIZED (
            {_state_claim_candidates_sql(sync_type_scope)}
        ),
        open_groups AS MATERIALIZED (
            SELECT g.team_id, g.schema_id
            FROM (SELECT DISTINCT c.team_id, c.schema_id FROM claimable c) g
            WHERE NOT EXISTS (
                    SELECT 1
                    FROM {BATCH_TABLE} x
                    WHERE x.team_id = g.team_id
                        AND x.schema_id = g.schema_id
                        AND x.created_at > now() - interval '{PARTITION_PRUNING_INTERVAL}'
                        AND x.latest_state = 'executing'
                )
                AND NOT EXISTS (
                    SELECT 1
                    FROM {LEASE_TABLE} l
                    WHERE l.team_id = g.team_id
                        AND l.schema_id = g.schema_id
                        AND l.expires_at > now()
                        AND l.owner_token != %(owner)s
                )
        ),
        narrow AS MATERIALIZED (
            SELECT c.id, c.created_at
            FROM claimable c
            JOIN open_groups g ON g.team_id = c.team_id AND g.schema_id = c.schema_id
            WHERE NOT EXISTS (
                    SELECT 1
                    FROM {BATCH_TABLE} f
                    WHERE f.run_uuid = c.run_uuid
                        AND f.created_at > now() - interval '{PARTITION_PRUNING_INTERVAL}'
                        AND f.latest_state = 'failed'
                )
                AND NOT EXISTS (
                    SELECT 1
                    FROM {BATCH_TABLE} h
                    WHERE h.run_uuid = c.run_uuid
                        AND h.batch_index < c.batch_index
                        AND h.created_at > now() - interval '{PARTITION_PRUNING_INTERVAL}'
                        AND (
                            h.latest_state = 'executing'
                            OR (
                                h.latest_state = 'waiting_retry'
                                AND h.state_changed_at > now() - make_interval(
                                    secs => %(backoff)s * GREATEST(h.latest_attempt, 1)
                                )
                            )
                        )
                )
            ORDER BY
                row_number() OVER (
                    PARTITION BY c.team_id ORDER BY c.created_at ASC, c.batch_index ASC
                ) ASC,
                c.created_at ASC,
                c.batch_index ASC
            LIMIT %(limit)s
        )
    """


# (team_id, schema_id, run_uuid, batch_index, latest state, sync_type), oldest first.
_BatchSpec = tuple[int, str, str, int, str, str]

_SERIALIZED_GROUPS: list[_BatchSpec] = [
    (1, "s-busy", "run-1", 0, "executing", "incremental"),
    (1, "s-busy", "run-1", 1, "pending", "incremental"),
    (1, "s-busy", "run-2", 0, "pending", "incremental"),
    (1, "s-open", "run-3", 0, "pending", "incremental"),
    (1, "s-open", "run-3", 1, "pending", "incremental"),
    (2, "s-other", "run-4", 0, "pending", "incremental"),
    (2, "s-other", "run-5", 0, "pending", "incremental"),
]
_GATED_RUNS: list[_BatchSpec] = [
    (1, "s-failed", "run-1", 0, "failed", "incremental"),
    (1, "s-failed", "run-1", 1, "pending", "incremental"),
    (1, "s-failed", "run-2", 0, "pending", "incremental"),
    (2, "s-retry", "run-3", 0, "pending", "incremental"),
    (2, "s-retry", "run-3", 1, "waiting_retry", "incremental"),
    (2, "s-retry", "run-3", 2, "pending", "incremental"),
    (3, "s-healthy", "run-4", 0, "pending", "incremental"),
    (3, "s-waiting", "run-5", 0, "waiting", "incremental"),
    (3, "s-done", "run-6", 0, "succeeded", "incremental"),
]
_LEASED_GROUPS: list[_BatchSpec] = [
    (1, "s-foreign", "run-1", 0, "pending", "incremental"),
    (1, "s-free", "run-2", 0, "pending", "incremental"),
    (2, "s-own", "run-3", 0, "pending", "incremental"),
    (3, "s-expired", "run-4", 0, "pending", "incremental"),
]
_MIXED_TEAMS: list[_BatchSpec] = [
    (1, "s-a", "run-1", 0, "pending", "full_refresh"),
    (1, "s-a", "run-1", 1, "pending", "full_refresh"),
    (1, "s-b", "run-2", 0, "pending", "cdc"),
    (2, "s-c", "run-3", 0, "pending", "incremental"),
    (1, "s-a", "run-1", 2, "pending", "full_refresh"),
    (3, "s-d", "run-4", 0, "pending", "cdc"),
    (3, "s-d", "run-4", 1, "pending", "cdc"),
    (2, "s-e", "run-5", 0, "pending", "append"),
]
# (team_id, schema_id, owner, seconds until expiry)
_LEASES: list[tuple[int, str, str, int]] = [
    (1, "s-foreign", OWNER_B, 300),
    (2, "s-own", OWNER_A, 300),
    (3, "s-expired", OWNER_B, -1),
]


async def _bulk_insert_batches(
    conn: psycopg.AsyncConnection[Any], *, teams: int = 1, per_team: int, **overrides: Any
) -> None:
    # One statement for many rows: batch_index 0..per_team-1 for team_id 1..teams (or the team_id override).
    values = {**_BATCH_DEFAULTS, **overrides}
    columns = [k for k in values if k not in ("team_id", "batch_index", "metadata")]
    team_sql = "%(team_id)s" if "team_id" in overrides else "t"
    await conn.execute(
        f"INSERT INTO {BATCH_TABLE} (team_id, batch_index, {', '.join(columns)}) "
        f"SELECT {team_sql}, %(first_index)s + i, {', '.join(f'%({k})s' for k in columns)} "
        "FROM generate_series(1, %(teams)s) t, generate_series(0, %(per_team)s - 1) i",
        {**values, "teams": teams, "per_team": per_team, "first_index": overrides.get("batch_index", 0)},
    )


async def _explain_claim_window(conn: psycopg.AsyncConnection[Any], *, limit: int) -> dict[str, Any]:
    cur = await conn.execute(
        "EXPLAIN (ANALYZE, FORMAT JSON) WITH " + _claim_window_sql() + " SELECT * FROM narrow",
        {"backoff": 0, "owner": OWNER_A, "limit": limit, "team_cursor": 0},
    )
    row = await cur.fetchone()
    assert row is not None
    plan = row[0] if isinstance(row[0], list) else json.loads(row[0])
    return plan[0]["Plan"]


def _plan_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [node] + [n for child in node.get("Plans", []) for n in _plan_nodes(child)]


@pytest.mark.django_db(transaction=True)
class TestClaimWindow:
    async def _seed(self, conn, batches: list[_BatchSpec]) -> None:
        for team_id, schema_id, run_uuid, batch_index, state, sync_type in batches:
            bid = await _insert_batch(
                conn,
                team_id=team_id,
                schema_id=schema_id,
                run_uuid=run_uuid,
                batch_index=batch_index,
                sync_type=sync_type,
            )
            if state != "pending":
                await BatchQueue.update_status(conn, batch_id=bid, job_state=state, attempt=1)

    async def _lease(self, conn, team_id: int, schema_id: str, owner: str, ttl: int = 300) -> None:
        await conn.execute(
            f"INSERT INTO {LEASE_TABLE} (team_id, schema_id, owner_token, expires_at) "
            "VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
            (team_id, schema_id, owner, ttl),
        )

    @pytest.mark.parametrize("limit", [2, 3, 50])
    @pytest.mark.parametrize("start", [None, 2], ids=["no_cursor", "cursor_mid_queue"])
    @pytest.mark.parametrize(
        "batches,leases,sync_types",
        [
            pytest.param(_SERIALIZED_GROUPS, [], None, id="serialized_groups"),
            pytest.param(_GATED_RUNS, [], None, id="gated_runs"),
            pytest.param(_LEASED_GROUPS, _LEASES, None, id="leases_held"),
            pytest.param(_MIXED_TEAMS, [], None, id="mixed_teams"),
            pytest.param(_MIXED_TEAMS, [], ["cdc", "append"], id="mixed_teams_one_fleet"),
        ],
    )
    @pytest.mark.asyncio
    async def test_bounded_window_claims_what_an_unbounded_scan_claims(
        self, conn, batches, leases, sync_types, start, limit
    ):
        await self._seed(conn, batches)
        for team_id, schema_id, owner, ttl in leases:
            await self._lease(conn, team_id, schema_id, owner, ttl)
        scope_sql, scope_params = sync_type_scope_sql(sync_types=sync_types)
        cur = await conn.execute(
            "WITH " + _unbounded_claim_window_sql(scope_sql) + " SELECT id::text FROM narrow",
            {"backoff": 3600, "owner": OWNER_A, "limit": limit, **scope_params},
        )
        expected = {row[0] for row in await cur.fetchall()}

        claimed = await _claim(
            conn,
            limit=limit,
            retry_backoff_base_seconds=3600,
            sync_types=sync_types,
            cursor=None if start is None else ClaimCursor(team_id=start),
        )

        assert expected, "the scenario must leave something to claim"
        assert {str(b.id) for b in claimed} == expected

    @pytest.mark.parametrize(
        "teams,window,start,random_start,expected_windows",
        [
            pytest.param(5, 2, 0, None, [[1, 2], [3, 4], [1, 5]], id="rotates_and_wraps"),
            pytest.param(5, 2, 4, None, [[1, 5], [2, 3]], id="wraps_inside_one_window"),
            pytest.param(5, 2, 99, None, [[1, 2]], id="cursor_past_the_last_team_starts_over"),
            pytest.param(5, 2, None, 3, [[4, 5], [1, 2]], id="first_claim_starts_at_a_random_team"),
            pytest.param(3, 3, 0, None, [[1, 2, 3], [1, 2, 3]], id="queue_of_exactly_one_window"),
            pytest.param(4, 3, 0, None, [[1, 2, 3], [1, 2, 4]], id="one_team_more_than_the_window"),
        ],
    )
    @pytest.mark.asyncio
    async def test_consecutive_claims_rotate_through_every_team(
        self, conn, teams, window, start, random_start, expected_windows
    ):
        for team_id in range(1, teams + 1):
            await _insert_batch(conn, team_id=team_id, schema_id=f"s-{team_id}", run_uuid=f"run-{team_id}")
        cursor = ClaimCursor(team_id=start)

        windows = []
        with (
            patch(f"{_JOBS_DB}.CLAIM_WINDOW_TEAMS", window),
            patch(f"{_JOBS_DB}.random.randint", return_value=random_start),
        ):
            for _ in expected_windows:
                claimed = await _claim(conn, cursor=cursor)
                windows.append(sorted(b.team_id for b in claimed))

        assert windows == expected_windows

    @pytest.mark.parametrize(
        "open_team,max_windows,expected_teams,expected_cursor",
        [
            pytest.param(6, 20, [6], 6, id="reads_on_past_windows_with_nothing_open"),
            pytest.param(6, 1, [], 2, id="an_empty_window_still_moves_the_cursor"),
            pytest.param(None, 20, [], 2, id="stops_after_one_turn_over_all_teams"),
        ],
    )
    @pytest.mark.asyncio
    async def test_windows_with_nothing_open_do_not_end_the_claim(
        self, conn, open_team, max_windows, expected_teams, expected_cursor
    ):
        for team_id in range(1, 7):
            await _insert_batch(conn, team_id=team_id, schema_id=f"s-{team_id}", run_uuid=f"run-{team_id}")
            if team_id != open_team:
                await self._lease(conn, team_id, f"s-{team_id}", OWNER_B)
        cursor = ClaimCursor(team_id=0)

        with patch(f"{_JOBS_DB}.CLAIM_WINDOW_TEAMS", 2), patch(f"{_JOBS_DB}.CLAIM_MAX_EMPTY_WINDOWS", max_windows):
            claimed = await _claim(conn, cursor=cursor)

        assert ([b.team_id for b in claimed], cursor.team_id) == (expected_teams, expected_cursor)

    @pytest.mark.parametrize("outcome", ["no_team_holds_work", "claim_fails"])
    @pytest.mark.asyncio
    async def test_cursor_is_unset_when_a_claim_finds_no_team_or_fails(self, conn, outcome):
        cursor = ClaimCursor(team_id=5)

        if outcome == "claim_fails":
            await conn.close()
            with pytest.raises(psycopg.Error):
                await _claim(conn, cursor=cursor)
        else:
            assert await _claim(conn, cursor=cursor) == []

        assert cursor.team_id is None

    @pytest.mark.asyncio
    async def test_backlog_of_a_closed_group_does_not_hide_the_other_groups_of_its_team(self, conn):
        busy = await _insert_batch(conn, schema_id="s-busy", run_uuid="run-busy", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=busy, job_state="executing", attempt=1)
        for i in range(1, 5):
            await _insert_batch(conn, schema_id="s-busy", run_uuid="run-busy", batch_index=i)
        await _insert_batch(conn, schema_id="s-open", run_uuid="run-open")

        with patch(f"{_JOBS_DB}.CLAIM_WINDOW_TEAM_DEPTH", 2):
            claimed = await _claim(conn, limit=1)

        assert [b.schema_id for b in claimed] == ["s-open"]

    @pytest.mark.parametrize("held", [49, 60])
    @pytest.mark.parametrize("blocker_state", ["failed", "waiting_retry"])
    @pytest.mark.asyncio
    async def test_batches_held_by_a_run_gate_do_not_hide_the_other_groups_of_their_team(
        self, conn, blocker_state, held
    ):
        blocker = await _insert_batch(conn, schema_id="s-held", run_uuid="run-held", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=blocker, job_state=blocker_state, attempt=1)
        await _bulk_insert_batches(
            conn, team_id=1, per_team=held, schema_id="s-held", run_uuid="run-held", batch_index=1
        )
        for i in range(3):
            await _insert_batch(conn, schema_id="s-open", run_uuid="run-open", batch_index=i)

        claimed = await _claim(conn, limit=50, retry_backoff_base_seconds=3600)

        assert [(b.schema_id, b.batch_index) for b in claimed] == [("s-open", 0), ("s-open", 1), ("s-open", 2)]

    @pytest.mark.parametrize(
        "round_cap,expected",
        [
            pytest.param(5, ["s-open"], id="each_round_reads_past_the_runs_found_held"),
            pytest.param(2, [], id="held_runs_deeper_than_the_round_cap_hide_the_team"),
        ],
    )
    @pytest.mark.asyncio
    async def test_several_held_runs_take_one_scan_round_each(self, conn, round_cap, expected):
        for run in ("run-a", "run-b", "run-c"):
            failed = await _insert_batch(conn, schema_id="s-held", run_uuid=run, batch_index=0)
            await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
            for i in (1, 2):
                await _insert_batch(conn, schema_id="s-held", run_uuid=run, batch_index=i)
        await _insert_batch(conn, schema_id="s-open", run_uuid="run-open")

        with (
            patch(f"{_JOBS_DB}.CLAIM_WINDOW_TEAM_DEPTH", 2),
            patch(f"{_JOBS_DB}.CLAIM_WINDOW_GATE_ROUNDS", round_cap),
        ):
            claimed = await _claim(conn, limit=1)

        assert [b.schema_id for b in claimed] == expected

    @pytest.mark.asyncio
    async def test_scan_rounds_keep_the_batches_ahead_of_a_blocker_in_their_own_run(self, conn):
        await _bulk_insert_batches(conn, team_id=1, per_team=81, schema_id="s-run", run_uuid="run-long")
        cur = await conn.execute(f"SELECT id::text FROM {BATCH_TABLE} WHERE run_uuid = 'run-long' AND batch_index = 5")
        row = await cur.fetchone()
        assert row is not None
        await BatchQueue.update_status(conn, batch_id=row[0], job_state="waiting_retry", attempt=1)

        claimed = await _claim(conn, limit=50, retry_backoff_base_seconds=3600)

        assert [b.batch_index for b in claimed] == [0, 1, 2, 3, 4]

    @pytest.mark.asyncio
    async def test_per_team_scan_stops_at_the_depth_on_a_partition_one_team_fills(self, conn):
        # The shared test tables are not partitioned, and the plan under test only exists
        # with partitions: one team fills a daily partition, so the planner expects every
        # team to hold that many rows there.
        table = "sourcebatch_skew_test"
        deep_rows, small_teams = 5000, 40
        await conn.execute(f"DROP TABLE IF EXISTS {table}")
        await conn.execute(
            f"CREATE TABLE {table} (LIKE {BATCH_TABLE} INCLUDING DEFAULTS) PARTITION BY RANGE (created_at)"
        )
        try:
            await conn.execute(
                f"CREATE INDEX ON {table} (team_id, created_at, batch_index) "
                "WHERE latest_state IN ('pending', 'waiting_retry')"
            )
            await conn.execute(
                f"CREATE INDEX ON {table} (run_uuid, latest_state, batch_index) "
                "WHERE latest_state IN ('executing', 'waiting_retry', 'failed')"
            )
            await conn.execute(f"CREATE INDEX ON {table} (team_id, schema_id) WHERE latest_state = 'executing'")
            for name, start, end in (("deep", 2, 1), ("recent", 1, -1)):
                await conn.execute(
                    f"CREATE TABLE {table}_{name} PARTITION OF {table} FOR VALUES "
                    f"FROM (current_date - {start}) TO (current_date - {end})"
                )
            columns = [k for k in _BATCH_DEFAULTS if k not in ("team_id", "batch_index", "run_uuid", "metadata")]
            insert = (
                f"INSERT INTO {table} (team_id, batch_index, run_uuid, created_at, {', '.join(columns)}) "
                f"SELECT {{select}}, {', '.join(f'%({k})s' for k in columns)} FROM generate_series(1, %(rows)s) g"
            )
            await conn.execute(
                insert.format(select="1, g, 'run-deep', (current_date - 2)::timestamptz + g * interval '1 second'"),
                {**_BATCH_DEFAULTS, "rows": deep_rows},
            )
            await conn.execute(
                insert.format(select="1 + g, 0, 'run-' || g, now() - interval '1 hour'"),
                {**_BATCH_DEFAULTS, "rows": small_teams},
            )
            await conn.execute(f"ANALYZE {table}")

            with patch(f"{_JOBS_DB}.BATCH_TABLE", table):
                plan = await _explain_claim_window(conn, limit=50)
        finally:
            await conn.execute(f"DROP TABLE IF EXISTS {table}")

        deep_scans = [n for n in _plan_nodes(plan) if n.get("Relation Name") == f"{table}_deep"]
        assert deep_scans
        assert {n["Node Type"] for n in deep_scans} <= {"Index Scan", "Index Only Scan"}
        # A scan and sort of the partition for each team reads deep_rows x (small_teams + 1).
        assert sum(n["Actual Rows"] * n["Actual Loops"] for n in deep_scans) <= 2 * 50 + small_teams + 1

    @pytest.mark.asyncio
    async def test_claim_reads_only_the_closed_groups_of_its_window(self, conn):
        # Past a few thousand rows a hashed sub-plan over every closed group stops fitting in
        # work_mem, and the plan compares each candidate with the whole set.
        await _insert_batch(conn, team_id=1, schema_id="s-leased", run_uuid="run-leased")
        await _insert_batch(conn, team_id=1, schema_id="s-open", run_uuid="run-open")
        await self._lease(conn, 1, "s-leased", OWNER_B)
        await conn.execute(
            f"INSERT INTO {LEASE_TABLE} (team_id, schema_id, owner_token, expires_at) "
            "SELECT 1000 + g, 's-' || g, %s, now() + interval '5 minutes' FROM generate_series(1, 20000) g",
            (OWNER_B,),
        )
        await conn.execute(f"ANALYZE {LEASE_TABLE}")

        plan = await _explain_claim_window(conn, limit=50)
        claimed = await _claim(conn)

        closed = [n for n in _plan_nodes(plan) if n.get("Subplan Name") == "CTE closed_groups"]
        assert [n["Actual Rows"] for n in closed] == [1]
        assert [b.schema_id for b in claimed] == ["s-open"]

    @pytest.mark.asyncio
    async def test_claim_reads_a_bounded_window_of_a_deep_backlog(self, conn):
        teams, per_team, window_teams, depth = 40, 5, 3, 2
        await _bulk_insert_batches(conn, teams=teams, per_team=per_team)
        # Tables this small make a scan of everything the cheapest plan. The settings
        # leave the index-driven plans that a production-size table gets. Sorts stay
        # enabled: a per-team scan that sorts is a plan production can pick.
        for setting in ("enable_seqscan", "enable_bitmapscan"):
            await conn.execute(f"SET {setting} = off")
        with patch(f"{_JOBS_DB}.CLAIM_WINDOW_TEAMS", window_teams), patch(f"{_JOBS_DB}.CLAIM_WINDOW_TEAM_DEPTH", depth):
            plan = await _explain_claim_window(conn, limit=2)

        rows_read = sum(
            n["Actual Rows"] * n["Actual Loops"] for n in _plan_nodes(plan) if n.get("Relation Name") == BATCH_TABLE
        )
        # One row per team seek, plus at most every candidate of the window's teams
        # when the scan sorts. The other 37 teams of the backlog do not enter.
        assert rows_read <= (window_teams + 1) + window_teams * per_team


@pytest.mark.django_db(transaction=True)
class TestGetQueueDepth:
    @pytest.mark.asyncio
    async def test_empty_queue_reads_all_zero(self, conn):
        # Every aggregate is NULL over no rows; the share must come back as 0,
        # not as a division by zero or a NULL the gauge cannot take.
        assert await BatchQueue.get_queue_depth(conn) == QueueDepth(
            claimable_batches=0,
            claimable_groups=0,
            top_groups_claimable_share=0.0,
            slot_waiting_batches=0,
            serialized_batches=0,
        )

    @pytest.mark.asyncio
    async def test_counts_claimable_states_within_eligibility_window(self, conn):
        # Feeds the queue-depth gauge; dropping a state or the window bound here
        # makes the backpressure signal lie.
        await _insert_batch(conn, batch_index=0, run_uuid="r-a")
        retry = await _insert_batch(conn, batch_index=1, run_uuid="r-a")
        await BatchQueue.update_status(conn, batch_id=retry, job_state="waiting_retry", attempt=1)
        done = await _insert_batch(conn, batch_index=2, run_uuid="r-a")
        await BatchQueue.update_status(conn, batch_id=done, job_state="succeeded", attempt=1)
        expired = await _insert_batch(conn, batch_index=0, run_uuid="r-old")
        await conn.execute(f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '7 days' WHERE id = %s", (expired,))

        assert await BatchQueue.get_queue_depth(conn) == QueueDepth(
            claimable_batches=2,
            claimable_groups=1,
            top_groups_claimable_share=1.0,
            slot_waiting_batches=2,
            serialized_batches=0,
        )

    @pytest.mark.asyncio
    async def test_one_deep_group_among_shallow_ones_reads_as_concentrated(self, conn):
        executing = await _insert_batch(conn, schema_id="deep", run_uuid="run-deep", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=executing, job_state="executing", attempt=1)
        for batch_index in range(1, 11):
            await _insert_batch(conn, schema_id="deep", run_uuid="run-deep", batch_index=batch_index)
        for n in range(1, 7):
            await _insert_batch(conn, schema_id=f"shallow-{n}", run_uuid=f"run-shallow-{n}", batch_index=1)
        busy_shallow = await _insert_batch(conn, schema_id="shallow-1", run_uuid="run-shallow-1", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=busy_shallow, job_state="executing", attempt=1)

        depth = await BatchQueue.get_queue_depth(conn)

        # Top 5 by depth: the deep group (10) plus four shallow ones (1 each) of 16.
        assert depth == QueueDepth(
            claimable_batches=16,
            claimable_groups=7,
            top_groups_claimable_share=14 / 16,
            slot_waiting_batches=5,
            serialized_batches=11,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "sibling_state,sibling_run,expected_slot_waiting,expected_serialized",
        [
            ("executing", "run-1", 0, 1),
            # The busy check is per group, not per run, matching the claim query's schema-busy gate.
            ("executing", "run-2", 0, 1),
            ("succeeded", "run-1", 1, 0),
            ("waiting", "run-1", 1, 0),
            # A failure in another run of the same group blocks nothing here.
            ("failed", "run-2", 1, 0),
        ],
    )
    async def test_only_an_executing_batch_in_the_group_serializes_its_waiting_work(
        self, conn, sibling_state, sibling_run, expected_slot_waiting, expected_serialized
    ):
        sibling = await _insert_batch(conn, run_uuid=sibling_run, batch_index=0)
        await BatchQueue.update_status(conn, batch_id=sibling, job_state=sibling_state, attempt=1)
        await _insert_batch(conn, run_uuid="run-1", batch_index=1)

        depth = await BatchQueue.get_queue_depth(conn)

        assert depth.claimable_batches == 1
        assert (depth.slot_waiting_batches, depth.serialized_batches) == (expected_slot_waiting, expected_serialized)

    @pytest.mark.asyncio
    async def test_blocked_batches_stay_in_the_depth_but_leave_the_split(self, conn):
        # A run holding a failed batch can never be claimed. Its leftovers must keep
        # the depth gauge's meaning (the claim query could scan them), but counting
        # them as waiting work would report capacity demand that no slot can serve,
        # the distortion that made the age gauge exclude them.
        failed = await _insert_batch(conn, schema_id="dead", run_uuid="run-dead", batch_index=0)
        await BatchQueue.update_status(conn, batch_id=failed, job_state="failed", attempt=1)
        await _insert_batch(conn, schema_id="dead", run_uuid="run-dead", batch_index=1)
        await _insert_batch(conn, schema_id="dead", run_uuid="run-dead", batch_index=2)
        await _insert_batch(conn, schema_id="live", run_uuid="run-live", batch_index=0)

        depth = await BatchQueue.get_queue_depth(conn)
        freshness = await BatchQueue.get_queue_freshness(conn, backlog_threshold_seconds=0)

        assert depth == QueueDepth(
            claimable_batches=3,
            claimable_groups=1,
            top_groups_claimable_share=1.0,
            slot_waiting_batches=1,
            serialized_batches=0,
        )
        assert depth.slot_waiting_batches is not None
        assert depth.serialized_batches is not None
        assert depth.claimable_batches - freshness.blocked_batches == (
            depth.slot_waiting_batches + depth.serialized_batches
        )

    @pytest.mark.asyncio
    async def test_probe_uses_the_partial_indexes(self, conn):
        # Every pod runs this probe on its own timer. The scan must stay on
        # sb_claimable_idx, and the per-run and per-group gates must stay index
        # probes; a predicate edit that widens either falls back to scanning
        # every retained partition on every pod, every reconcile interval.
        # A per-group executing EXISTS adds a second SubPlan, and can plan on the
        # full sb_team_schema_idx and read every batch of each group.
        await _seed_gate_probe_population(conn)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute("EXPLAIN (FORMAT TEXT) " + _queue_depth_sql(), {"top_groups": 5})
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")

        assert "sb_claimable_idx" in plan
        assert "sb_run_gate_idx" in plan
        assert "sb_schema_busy_idx" in plan
        assert plan.count("SubPlan") == 1

    @pytest.mark.asyncio
    async def test_headline_count_is_an_index_only_walk_of_the_claimable_index(self, conn):
        # The count must stay free of the per-run and per-group probes: it is the
        # statement that has to finish when a backlog defeats the breakdown.
        await _insert_batch(conn)
        await conn.execute("SET enable_seqscan = off")
        try:
            cur = await conn.execute("EXPLAIN (FORMAT TEXT) " + _claimable_count_sql())
            plan = "\n".join(row[0] for row in await cur.fetchall())
        finally:
            await conn.execute("SET enable_seqscan = on")

        assert "sb_claimable_idx" in plan
        assert "sb_run_gate_idx" not in plan
        assert "sb_schema_busy_idx" not in plan
        assert "SubPlan" not in plan

    @pytest.mark.asyncio
    async def test_breakdown_timeout_keeps_the_count_and_blanks_the_split(self, conn):
        await _insert_batch(conn, batch_index=0, run_uuid="r-a")
        await _insert_batch(conn, batch_index=1, run_uuid="r-a")

        with patch(
            "products.warehouse_sources_queue.backend.core.jobs_db._queue_depth_sql",
            return_value="SELECT pg_sleep(2), 0, 0, 0, 0",
        ):
            depth = await BatchQueue.get_queue_depth(conn, statement_timeout_ms=200)

        assert depth == QueueDepth(
            claimable_batches=2,
            claimable_groups=None,
            top_groups_claimable_share=None,
            slot_waiting_batches=None,
            serialized_batches=None,
        )


@pytest.mark.django_db(transaction=True)
class TestClaimEligibilityWindow:
    """Batches old enough to have lost their parquet to retention must never be
    claimed or recovery-swept — but the claim gates must keep seeing them."""

    @pytest.mark.parametrize("age,claimable", [("6 days", True), ("7 days", False)])
    @pytest.mark.asyncio
    async def test_claim_excludes_batches_past_eligibility_window(self, conn, age, claimable):
        bid = await _insert_batch(conn)
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '{age}' WHERE id = %s",
            [bid],
        )

        batches = await _claim(conn)

        assert len(batches) == (1 if claimable else 0)
        await _release(conn, batches=batches)

    @pytest.mark.parametrize(
        "gate_state,old_run_uuid",
        [
            ("executing", "run-other"),  # schema-busy gate: old executing batch in a sibling run
            ("failed", "run-x"),  # failed-run gate: old failed batch in the same run
        ],
    )
    @pytest.mark.asyncio
    async def test_gates_still_see_batches_past_eligibility_window(self, conn, gate_state, old_run_uuid):
        # Guards against "optimizing" CLAIM_ELIGIBILITY_INTERVAL into the NOT
        # EXISTS gates: a 7-day-old row still exists and must keep gating until
        # retention actually removes it, or two runs of one schema overlap.
        old = await _insert_batch(conn, batch_index=0, run_uuid=old_run_uuid)
        await BatchQueue.update_status(conn, batch_id=old, job_state=gate_state, attempt=1)
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '7 days' WHERE id = %s",
            [old],
        )
        await _insert_batch(conn, batch_index=1, run_uuid="run-x")

        assert await _claim(conn) == []

    @pytest.mark.parametrize("age,collected", [("6 days", True), ("7 days", False)])
    @pytest.mark.asyncio
    async def test_recovery_sweep_excludes_batches_past_eligibility_window(self, conn, age, collected):
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120)
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET created_at = now() - interval '{age}' WHERE id = %s",
            [bid],
        )

        stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)

        assert len(stale) == (1 if collected else 0)

    def test_eligibility_window_stays_below_retention_window(self):
        from posthog.temporal.warehouse_sources_queue_partition_management.activities import RETENTION_DAYS

        match = re.fullmatch(r"(?:(\d+) days?)?\s*(?:(\d+) hours?)?", CLAIM_ELIGIBILITY_INTERVAL.strip())
        assert match, f"unparseable CLAIM_ELIGIBILITY_INTERVAL: {CLAIM_ELIGIBILITY_INTERVAL!r}"
        window = timedelta(days=int(match.group(1) or 0), hours=int(match.group(2) or 0))

        assert timedelta(0) < window < timedelta(days=RETENTION_DAYS), (
            "CLAIM_ELIGIBILITY_INTERVAL must stay below RETENTION_DAYS: a claimable "
            "batch's parquet must still exist when the retention sweep runs"
        )


@pytest.mark.django_db(transaction=True)
class TestSyncTypeFleetPartition:
    @pytest.mark.asyncio
    async def test_allowlist_and_denylist_fleets_partition_the_queue(self, conn, conn_b):
        # Two fleets with complementary scopes must claim disjoint sets that
        # together cover every class — a class neither fleet claims would sit in
        # the queue until partition pruning.
        cdc_bid = await _insert_batch(conn, team_id=1, schema_id="cdc-s", run_uuid="cdc-run", sync_type="cdc")
        fr_bid = await _insert_batch(conn, team_id=2, schema_id="fr-s", run_uuid="fr-run", sync_type="full_refresh")
        inc_bid = await _insert_batch(conn, team_id=3, schema_id="inc-s", run_uuid="inc-run", sync_type="incremental")

        cdc_fleet = await _claim(conn, owner=OWNER_A, sync_types=["cdc"])
        general_fleet = await _claim(conn_b, owner=OWNER_B, exclude_sync_types=["cdc"])

        assert [str(b.id) for b in cdc_fleet] == [cdc_bid]
        assert {str(b.id) for b in general_fleet} == {fr_bid, inc_bid}

    @pytest.mark.asyncio
    async def test_filter_leaves_schema_busy_gate_class_blind(self, conn):
        # A CDC schema's initial snapshot enqueues full_refresh batches, which run
        # on the other fleet. While one is executing, a cdc-scoped claim must still
        # see the schema as busy — scoping the busy gate itself would let two
        # fleets write the same schema's table concurrently.
        snapshot_bid = await _insert_batch(conn, schema_id="S", run_uuid="snapshot-run", sync_type="full_refresh")
        await _insert_batch(conn, schema_id="S", run_uuid="cdc-run", sync_type="cdc")
        control_bid = await _insert_batch(conn, team_id=2, schema_id="T", run_uuid="t-run", sync_type="cdc")
        await BatchQueue.update_status(conn, batch_id=snapshot_bid, job_state="executing", attempt=1)

        batches = await _claim(conn, sync_types=["cdc"])

        assert [str(b.id) for b in batches] == [control_bid]

    @pytest.mark.asyncio
    async def test_stale_sweep_scoped_to_fleet_classes(self, conn):
        # Each fleet judges staleness against its own recovery grace, so its sweep
        # must only recover its own classes: an unscoped short-grace sweep would
        # re-queue a batch the other fleet still considers mid-write.
        cdc_bid = await _insert_batch(conn, schema_id="cdc-s", run_uuid="cdc-run", sync_type="cdc")
        fr_bid = await _insert_batch(conn, team_id=2, schema_id="fr-s", run_uuid="fr-run", sync_type="full_refresh")
        await _insert_backdated_executing(conn, batch_id=cdc_bid, age_seconds=120)
        await _insert_backdated_executing(conn, batch_id=fr_bid, age_seconds=120)

        cdc_stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60, sync_types=["cdc"])
        all_stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)

        assert [str(b.id) for b in cdc_stale] == [cdc_bid]
        assert {str(b.id) for b in all_stale} == {cdc_bid, fr_bid}


@pytest.mark.django_db(transaction=True)
class TestRecoverySweepVsLiveOwner:
    @pytest.mark.asyncio
    async def test_owner_completion_between_scan_and_requeue_stays_succeeded(self, conn, _db_url):
        # The headline race: the sweep scans a stale executing batch, a resurrected
        # owner completes it, then the sweep's re-queue must yield instead of landing.
        bid = await _insert_batch(conn)
        await _insert_backdated_executing(conn, batch_id=bid, age_seconds=120, attempt=1)

        consumer = BatchConsumer(
            config=ConsumerConfig(database_url=_db_url, recovery_grace_seconds=60),
            process_batch=AsyncMock(),
        )
        consumer._recovery_conn = conn

        real_get_stale = DeltaBatchConsumerAdapter.get_stale_executing

        async def scan_then_owner_completes(adapter, c, **kwargs):
            stale = await real_get_stale(adapter, c, **kwargs)
            await BatchQueue.update_status(conn, batch_id=bid, job_state="succeeded", attempt=1)
            return stale

        with patch.object(DeltaBatchConsumerAdapter, "get_stale_executing", scan_then_owner_completes):
            await consumer._recovery_sweep()

        cur = await conn.execute(f"SELECT latest_state FROM {BATCH_TABLE} WHERE id = %s", (bid,))
        row = await cur.fetchone()
        assert row is not None and row[0] == "succeeded", "the sweep must not re-queue a batch its owner finished"


async def _backdate_batch_log(conn: psycopg.AsyncConnection[Any], *, batch_id: str, age_seconds: int) -> None:
    await conn.execute(
        f"UPDATE {STATUS_TABLE} SET created_at = created_at - make_interval(secs => %s) WHERE batch_id = %s",
        [age_seconds, batch_id],
    )
    await conn.execute(
        f"UPDATE {BATCH_TABLE} SET state_changed_at = state_changed_at - make_interval(secs => %s) WHERE id = %s",
        [age_seconds, batch_id],
    )


async def _batch_created_at(conn: psycopg.AsyncConnection[Any], batch_id: str) -> Any:
    cur = await conn.execute(f"SELECT created_at FROM {BATCH_TABLE} WHERE id = %s", (batch_id,))
    row = await cur.fetchone()
    assert row is not None
    return row[0]


@pytest.mark.django_db(transaction=True)
class TestShutdownInterruptions:
    @pytest.mark.parametrize(
        "writes,marked_attempt,with_created_at,expected_marked",
        [
            ([("executing", 1)], 1, True, 1),
            ([("executing", 1)], 1, False, 1),
            # The batch finished during the drain: the marker must not make it executing again.
            ([("executing", 1), ("succeeded", 1)], 1, True, 0),
            ([("executing", 1), ("waiting_retry", 1)], 1, True, 0),
            # Another consumer took the batch over at a later attempt.
            ([("executing", 1), ("waiting_retry", 1), ("executing", 2)], 1, True, 0),
        ],
        ids=["executing", "executing_without_created_at", "succeeded", "waiting_retry", "taken_over"],
    )
    @pytest.mark.asyncio
    async def test_marks_only_an_attempt_that_is_still_executing(
        self,
        conn,
        writes: list[tuple[str, int]],
        marked_attempt: int,
        with_created_at: bool,
        expected_marked: int,
    ):
        bid = await _insert_batch(conn)
        for job_state, attempt in writes:
            await BatchQueue.update_status(conn, batch_id=bid, job_state=job_state, attempt=attempt)
        state_before = await _batch_state(conn, bid)
        created_at = await _batch_created_at(conn, bid) if with_created_at else None

        marked = await BatchQueue.mark_shutdown_interruptions(
            conn, attempts=[ExecutingAttempt(batch_id=bid, batch_created_at=created_at, attempt=marked_attempt)]
        )

        assert marked == expected_marked
        assert await _batch_state(conn, bid) == state_before
        history = await BatchQueue.get_interruption_history(conn, batch_id=bid, attempt=marked_attempt)
        assert history.shutdown_marked is (expected_marked == 1)

    @pytest.mark.asyncio
    async def test_marker_keeps_the_attempt_start_as_its_time(self, conn):
        # A marker dated now() would sort above an owner write that committed after it, and it
        # would also restart the recovery grace clock of a batch that nothing runs any more.
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
        await _backdate_batch_log(conn, batch_id=bid, age_seconds=120)

        marked = await BatchQueue.mark_shutdown_interruptions(
            conn, attempts=[ExecutingAttempt(batch_id=bid, batch_created_at=None, attempt=1)]
        )

        assert marked == 1
        stale = await BatchQueue.get_stale_executing(conn, grace_seconds=60)
        assert [str(batch.id) for batch in stale] == [bid]

    @pytest.mark.asyncio
    async def test_history_counts_recovered_interruptions_of_one_batch_only(self, conn):
        bid = await _insert_batch(conn)
        other = await _insert_batch(conn, batch_index=1)
        interrupted = {"error": "executing interrupted by worker shutdown", "interrupted": True}
        for batch_id in (bid, other):
            await BatchQueue.update_status(conn, batch_id=batch_id, job_state="executing", attempt=1)
            await BatchQueue.mark_shutdown_interruptions(
                conn, attempts=[ExecutingAttempt(batch_id=batch_id, batch_created_at=None, attempt=1)]
            )
            await BatchQueue.update_status(
                conn, batch_id=batch_id, job_state="waiting_retry", attempt=1, error_response=interrupted
            )
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=2)
        await BatchQueue.update_status(
            conn, batch_id=bid, job_state="waiting_retry", attempt=2, error_response={"error": "boom"}
        )
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=3)

        latest = await BatchQueue.get_interruption_history(conn, batch_id=bid, attempt=3)
        first = await BatchQueue.get_interruption_history(conn, batch_id=bid, attempt=1)

        assert latest == InterruptionHistory(recovered=1, shutdown_marked=False)
        assert first == InterruptionHistory(recovered=1, shutdown_marked=True)

    @pytest.mark.parametrize(
        "shutdown_marked,expected_state",
        [(True, "waiting_retry"), (False, "failed")],
        ids=["shutdown_is_an_interruption", "unannounced_loss_uses_a_retry"],
    )
    @pytest.mark.asyncio
    async def test_sweep_requeues_a_batch_at_max_attempts_only_after_a_shutdown(
        self, conn, _db_url, shutdown_marked: bool, expected_state: str
    ):
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=3)
        if shutdown_marked:
            await BatchQueue.mark_shutdown_interruptions(
                conn, attempts=[ExecutingAttempt(batch_id=bid, batch_created_at=None, attempt=3)]
            )
        await _backdate_batch_log(conn, batch_id=bid, age_seconds=120)

        consumer = BatchConsumer(
            config=ConsumerConfig(database_url=_db_url, recovery_grace_seconds=60, max_attempts=3),
            process_batch=AsyncMock(),
        )
        consumer._recovery_conn = conn
        await consumer._recovery_sweep()

        state = await _batch_state(conn, bid)
        assert (state.state, state.attempt) == (expected_state, 3 if shutdown_marked else 0)
        history = await BatchQueue.get_interruption_history(conn, batch_id=bid, attempt=4)
        assert history.recovered == (1 if shutdown_marked else 0)


@pytest.mark.django_db(transaction=True)
class TestGetFailedRuns:
    """The reconcile sweep judges candidacy from the denormalized batch columns
    alone; these guard the candidacy rules and the dual-write derivation of the
    superseded flag they depend on."""

    async def _backdate_run_failure(self, conn: psycopg.AsyncConnection[Any], run_uuid: str, age_seconds: int) -> None:
        await conn.execute(
            f"UPDATE {STATUS_TABLE} SET created_at = created_at - make_interval(secs => %s) "
            f"WHERE batch_id IN (SELECT id FROM {BATCH_TABLE} WHERE run_uuid = %s)",
            [age_seconds, run_uuid],
        )
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET state_changed_at = state_changed_at - make_interval(secs => %s) "
            f"WHERE run_uuid = %s",
            [age_seconds, run_uuid],
        )

    @pytest.mark.parametrize(
        "grace_seconds,failure_age_seconds,expect_returned",
        [
            (0, 0, True),
            (3600, 0, False),  # too fresh: a fail_run may still be in flight
            (0, 90_000, False),  # older than the lookback window
        ],
    )
    @pytest.mark.asyncio
    async def test_failed_run_surfaces_between_grace_and_lookback(
        self, conn, grace_seconds, failure_age_seconds, expect_returned
    ):
        await _insert_batch(conn, run_uuid="run-f", job_id="job-f", metadata={"workflow_run_id": "wf-1"})
        await BatchQueue.fail_run(conn, run_uuid="run-f", team_id=1, schema_id="schema-1", reason="boom")
        if failure_age_seconds:
            await self._backdate_run_failure(conn, "run-f", failure_age_seconds)

        refs = await BatchQueue.get_failed_runs(conn, grace_seconds=grace_seconds, lookback_seconds=86_400, limit=10)

        if expect_returned:
            assert [(r.run_uuid, r.job_id, r.team_id, r.schema_id, r.reason) for r in refs] == [
                ("run-f", "job-f", 1, "schema-1", "boom")
            ]
            assert refs[0].workflow_run_id == "wf-1"
        else:
            assert refs == []

    @pytest.mark.parametrize(
        "batch_age_seconds,grace_seconds,expect_returned",
        [
            (3 * 86_400, 0, True),  # older than the lookback, but must not strand
            (0, 3600, False),  # grace applies too, measured on the fallback
        ],
    )
    @pytest.mark.asyncio
    async def test_legacy_rows_without_a_failure_timestamp(
        self, conn, batch_age_seconds, grace_seconds, expect_returned
    ):
        # Pre-dual-write rows are 'failed' with no state_changed_at, so batch
        # created_at stands in. It predates the failure, so measuring the lookback
        # on it would age the row out while its run is still stranded.
        await _insert_batch(conn, run_uuid="run-legacy", job_id="job-f")
        await BatchQueue.fail_run(conn, run_uuid="run-legacy", team_id=1, schema_id="schema-1", reason="boom")
        await conn.execute(
            f"UPDATE {BATCH_TABLE} SET state_changed_at = NULL, created_at = now() - make_interval(secs => %s) "
            f"WHERE run_uuid = 'run-legacy'",
            [batch_age_seconds],
        )

        refs = await BatchQueue.get_failed_runs(conn, grace_seconds=grace_seconds, lookback_seconds=86_400, limit=10)

        assert [r.run_uuid for r in refs] == (["run-legacy"] if expect_returned else [])

    @pytest.mark.asyncio
    async def test_superseded_runs_are_not_reconciled(self, conn, sync_conn):
        await _insert_batch(conn, run_uuid="run-old", job_id="job-f")
        await _insert_batch(conn, run_uuid="run-new", job_id="job-f")
        BatchQueue.supersede_other_runs(sync_conn, job_id="job-f", current_run_uuid="run-new")
        await _insert_batch(conn, run_uuid="run-failed", job_id="job-g", schema_id="schema-2")
        await BatchQueue.fail_run(conn, run_uuid="run-failed", team_id=1, schema_id="schema-2", reason="boom")

        refs = await BatchQueue.get_failed_runs(conn, grace_seconds=0, lookback_seconds=86_400, limit=10)

        assert [r.run_uuid for r in refs] == ["run-failed"]
        # The flag itself must be set: the post-LIMIT status re-check would also
        # hide run-old from this query, silently masking a broken derivation.
        cur = await conn.execute(f"SELECT bool_and(superseded) FROM {BATCH_TABLE} WHERE run_uuid = 'run-old'")
        row = await cur.fetchone()
        assert row is not None and row[0] is True

    @pytest.mark.asyncio
    async def test_pre_backfill_superseded_rows_stay_excluded(self, conn, sync_conn):
        # A failed row written before the superseded column existed reads false
        # until the backfill command runs; the status payload must still veto
        # reconciling it, or a job with a live newer run gets failed.
        await _insert_batch(conn, run_uuid="run-old", job_id="job-f")
        await _insert_batch(conn, run_uuid="run-new", job_id="job-f")
        BatchQueue.supersede_other_runs(sync_conn, job_id="job-f", current_run_uuid="run-new")
        await conn.execute(f"UPDATE {BATCH_TABLE} SET superseded = false WHERE run_uuid = 'run-old'")

        refs = await BatchQueue.get_failed_runs(conn, grace_seconds=0, lookback_seconds=86_400, limit=10)

        assert refs == []


class _StreamReader:
    def __init__(self, publisher: BatchStreamPublisher) -> None:
        self._publisher = publisher
        self._client = get_client(
            settings.WAREHOUSE_SOURCES_QUEUE_STREAM_REDIS_URL,
            socket_timeout=batch_stream.REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=batch_stream.REDIS_CONNECT_TIMEOUT_SECONDS,
        )

    def reset(self) -> None:
        assert self._publisher.flush(5)
        self._client.delete(settings.WAREHOUSE_SOURCES_QUEUE_STREAM_NAME)

    def read(self) -> list[dict[str, str]]:
        assert self._publisher.flush(5)
        return [
            {key.decode(): value.decode() for key, value in fields.items()}
            for _, fields in self._client.xrange(settings.WAREHOUSE_SOURCES_QUEUE_STREAM_NAME)
        ]

    def transitions(self) -> list[dict[str, str]]:
        keys = ("batch_id", "state", "attempt", "error_class")
        return [{key: entry[key] for key in keys} for entry in self.read()]


@pytest.fixture
def stream_reader():
    publisher = BatchStreamPublisher(error_backoff_initial_seconds=0.0)
    with (
        patch.object(batch_stream, "_publisher", publisher),
        patch.object(batch_stream, "feature_enabled_or_false", return_value=True),
    ):
        stream = _StreamReader(publisher)
        stream.reset()
        yield stream
        stream.reset()


@pytest.mark.django_db(transaction=True)
class TestBatchStream:
    @pytest.mark.asyncio
    async def test_insert_publishes_pending_with_the_batch_row(self, conn, stream_reader):
        bid = await _insert_batch(conn, team_id=7, schema_id="s-7", source_id="src-7", run_uuid="r-7", row_count=5)

        [entry] = stream_reader.read()

        created_at = await _batch_created_at(conn, bid)
        assert entry["ts"].isdigit()
        assert {k: v for k, v in entry.items() if k != "ts"} == {
            "batch_id": bid,
            "created_at": created_at.isoformat(),
            "team_id": "7",
            "schema_id": "s-7",
            "source_id": "src-7",
            "run_uuid": "r-7",
            "state": "pending",
            "attempt": "0",
            "row_count": "5",
            "byte_size": str(_BATCH_DEFAULTS["byte_size"]),
            "sync_type": _BATCH_DEFAULTS["sync_type"],
            "error_class": "",
        }

    def test_producer_inserts_publish_pending(self, _db_url, stream_reader):
        producer = PostgresProducer(
            database_url=_db_url,
            team_id=3,
            job_id="job-p",
            schema_id="schema-p",
            source_id="source-p",
            resource_name="r",
            sync_type="incremental",
            run_uuid="run-p",
            logger=MagicMock(),
        )
        try:
            producer.send_batch_notification(
                BatchWriteResult(batch_index=0, s3_path="s3://b/p", row_count=10, byte_size=99, timestamp_ns=1)
            )
            producer.send_final_batch_for_resumed_run("run-p")
        finally:
            producer.close()

        entries = stream_reader.read()
        assert [(e["state"], e["team_id"], e["run_uuid"], e["row_count"], e["byte_size"]) for e in entries] == [
            ("pending", "3", "run-p", "10", "99"),
            ("pending", "3", "run-p", "10", "99"),
        ]
        assert len({e["batch_id"] for e in entries}) == 2

    @pytest.mark.asyncio
    async def test_claim_publishes_claimed_for_each_claimed_batch(self, conn, stream_reader):
        first = await _insert_batch(conn, batch_index=0)
        second = await _insert_batch(conn, batch_index=1)
        await _insert_batch(conn, schema_id="schema-leased")
        await conn.execute(
            f"""INSERT INTO {LEASE_TABLE} (team_id, schema_id, owner_token, expires_at)
                VALUES (1, 'schema-leased', %s, now() + interval '5 minutes')""",
            (OWNER_B,),
        )
        stream_reader.reset()

        claimed = await _claim(conn)

        assert {str(b.id) for b in claimed} == {first, second}
        assert stream_reader.transitions() == [
            {"batch_id": first, "state": "claimed", "attempt": "0", "error_class": ""},
            {"batch_id": second, "state": "claimed", "attempt": "0", "error_class": ""},
        ]

    @pytest.mark.parametrize("guarded", [False, True])
    @pytest.mark.asyncio
    async def test_status_writes_publish_state_changes_only(self, conn, stream_reader, guarded):
        bid = await _insert_batch(conn)
        stream_reader.reset()
        write = BatchQueue.update_status_unless_failed if guarded else BatchQueue.update_status

        await write(conn, batch_id=bid, job_state="executing", attempt=1)
        # The consumer heartbeat re-inserts the same state and attempt.
        await write(conn, batch_id=bid, job_state="executing", attempt=1)
        await write(
            conn,
            batch_id=bid,
            job_state="waiting_retry",
            attempt=1,
            error_response={
                "error": "401 for https://customer.example.com/?api_key=sk_live_x",
                "error_class": "HTTPError",
            },
        )
        await write(conn, batch_id=bid, job_state="executing", attempt=2)
        await write(conn, batch_id=bid, job_state="succeeded", attempt=2)

        entries = stream_reader.read()
        assert [(e["state"], e["attempt"], e["error_class"]) for e in entries] == [
            ("executing", "1", ""),
            ("waiting_retry", "1", "HTTPError"),
            ("executing", "2", ""),
            ("succeeded", "2", ""),
        ]
        assert not any("customer.example.com" in value for entry in entries for value in entry.values())

    @pytest.mark.asyncio
    async def test_refused_write_over_failed_publishes_nothing(self, conn, stream_reader):
        bid = await _insert_batch(conn, run_uuid="run-guard")
        await BatchQueue.fail_run(conn, run_uuid="run-guard", team_id=1, schema_id="schema-1", reason="cancelled")
        stream_reader.reset()

        written = await BatchQueue.update_status_unless_failed(conn, batch_id=bid, job_state="succeeded", attempt=1)

        assert written is False
        assert stream_reader.read() == []

    @pytest.mark.parametrize(
        "transition, expected_error_class",
        [
            ("fail_run", "run_failed"),
            ("fail_run_sync", "run_failed"),
            ("fail_batches_for_job_sync", "job_failed"),
            ("supersede_other_runs", "superseded"),
        ],
    )
    @pytest.mark.asyncio
    async def test_bulk_fail_publishes_one_failed_entry_per_batch(
        self, conn, sync_conn, stream_reader, transition, expected_error_class
    ):
        doomed = [await _insert_batch(conn, run_uuid="run-old", job_id="job-b", batch_index=i) for i in range(3)]
        done = await _insert_batch(conn, run_uuid="run-old", job_id="job-b", batch_index=3)
        await BatchQueue.update_status(conn, batch_id=done, job_state="succeeded", attempt=1)
        stream_reader.reset()

        if transition == "fail_run":
            count = await BatchQueue.fail_run(conn, run_uuid="run-old", team_id=1, schema_id="schema-1", reason="x")
        elif transition == "fail_run_sync":
            count = BatchQueue.fail_run_sync(sync_conn, run_uuid="run-old", reason="x")
        elif transition == "fail_batches_for_job_sync":
            count = BatchQueue.fail_batches_for_job_sync(sync_conn, job_id="job-b", reason="x")
        else:
            count = BatchQueue.supersede_other_runs(
                sync_conn, job_id="job-b", current_run_uuid="run-new", spare_runs_with_progress=False
            )

        entries = stream_reader.read()
        assert count == 3
        assert sorted(e["batch_id"] for e in entries) == sorted(doomed)
        assert {(e["state"], e["attempt"], e["error_class"]) for e in entries} == {
            ("failed", "0", expected_error_class)
        }

    @pytest.mark.asyncio
    async def test_shutdown_marker_publishes_executing_with_shutdown_class(self, conn, stream_reader):
        bid = await _insert_batch(conn)
        await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=2)
        stream_reader.reset()

        marked = await BatchQueue.mark_shutdown_interruptions(
            conn, attempts=[ExecutingAttempt(batch_id=bid, batch_created_at=None, attempt=2)]
        )

        assert marked == 1
        assert stream_reader.transitions() == [
            {"batch_id": bid, "state": "executing", "attempt": "2", "error_class": "shutdown"}
        ]

    @pytest.mark.asyncio
    async def test_flag_off_publishes_nothing(self, conn, sync_conn, stream_reader):
        with patch.object(batch_stream, "feature_enabled_or_false", return_value=False):
            bid = await _insert_batch(conn, run_uuid="run-off", job_id="job-off")
            await _claim(conn)
            await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
            BatchQueue.fail_batches_for_job_sync(sync_conn, job_id="job-off", reason="x")

        assert stream_reader.read() == []
        assert (await _batch_state(conn, bid)).state == "failed"

    @pytest.mark.parametrize(
        "error",
        [redis.exceptions.TimeoutError("Timeout reading from socket"), redis.exceptions.ConnectionError("refused")],
    )
    @pytest.mark.asyncio
    async def test_redis_failure_never_fails_the_queue_write(self, conn, sync_conn, stream_reader, error):
        with patch.object(batch_stream, "get_client", side_effect=error):
            bid = await _insert_batch(conn, run_uuid="run-r", job_id="job-r")
            await BatchQueue.update_status(conn, batch_id=bid, job_state="executing", attempt=1)
            failed = BatchQueue.fail_batches_for_job_sync(sync_conn, job_id="job-r", reason="x")
            assert batch_stream.get_publisher().flush(5)

        assert failed == 1
        assert (await _batch_state(conn, bid)).state == "failed"
        assert stream_reader.read() == []

    @pytest.mark.asyncio
    async def test_write_inside_an_open_transaction_publishes_nothing(self, conn, sync_conn, stream_reader):
        await _insert_batch(conn, run_uuid="run-t", job_id="job-t")
        stream_reader.reset()

        with sync_conn.transaction():
            failed = BatchQueue.fail_batches_for_job_sync(sync_conn, job_id="job-t", reason="x")

        assert failed == 1
        assert stream_reader.read() == []
