"""Differential suite for the persisted primary-key index (`pk_index`).

The index may only make an upsert read fewer files. It must never change which rows the
upsert writes. So every case here applies the same writes to a deltalite table with the
index in some mode and to a reference (a delta-rs MERGE twin, or an in-memory model that
the MERGE twin checks on a few seeds), and compares the full logical content after every
step. Shadow mode probes every file the index decided, so each shadow upsert also asserts
`pk_index_shadow_false_negatives == 0`: a false negative is the one index failure that
loses data.

`DELTALITE_PK_INDEX_SEEDS` sets how many randomised sequences run (default 50), and
`DELTALITE_PK_INDEX_TWIN_SEEDS` how many of them also keep a MERGE twin (default 4).
"""

from __future__ import annotations

import os
import re
import sys
import json
import time
import uuid
import random
import shutil
import signal
import decimal
import datetime as dt
import textwrap
import threading
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import duckdb
import pyarrow as pa
import deltalake
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deltalite  # noqa: E402
from harness.common import (  # noqa: E402
    PARTITION_KEY,
    create_table,
    dedupe_keep_last,
    evolve_schema,
    gen_wide,
    merge_path,
    read_sorted,
    upsert_path,
    uuid_ids,
)
from test_parity import SCENARIOS  # noqa: E402

MODES = ["off", "write", "shadow", "on"]
INDEX_DIR = "_deltalite_pk_index"
COMMIT_RE = re.compile(r"^\d{20}\.json$")
DATA_NAME_RE = re.compile(r"^part-\d+-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-c000")


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def kv(ids: list, parts: list | str | None, v: int | list, key_type: pa.DataType | None = None) -> pa.Table:
    """`id` key, `v` value and the partition column, one row per id."""
    n = len(ids)
    if not isinstance(parts, list):
        parts = [parts] * n
    return pa.table(
        {
            "id": pa.array(ids, key_type or pa.int64()),
            "v": pa.array([v] * n if isinstance(v, int) else v, pa.int64()),
            PARTITION_KEY: pa.array(parts, pa.string()),
        }
    )


def per_partition(ids: list, parts: list[str | None], v: int) -> pa.Table:
    """Every id in every partition of `parts`."""
    return kv([i for _ in parts for i in ids], [p for p in parts for _ in ids], v)


def append(uri: str, data: pa.Table, partitioned: bool) -> None:
    deltalake.write_deltalake(uri, data, mode="append", partition_by=[PARTITION_KEY] if partitioned else None)


def segment_of(path: str) -> str | None:
    """The index segment a data file name encodes (DESIGN "File naming"), else None."""
    m = DATA_NAME_RE.match(path.rsplit("/", 1)[-1])
    if not m:
        return None
    u = uuid.UUID(m[1]).int
    if u >> 112 != 0xD17E or (u >> 76) & 0xF != 8 or (u >> 62) & 0x3 != 0b10:
        return None
    seg = (((u >> 80) & 0xFFFF_FFFF) << 50) | (((u >> 64) & 0xFFF) << 38) | ((u >> 24) & ((1 << 38) - 1))
    return f"{seg:021x}"


def live_paths(uri: str) -> list[str]:
    return deltalake.DeltaTable(uri).file_uris()


def live_segments(uri: str) -> set[str]:
    return {s for s in map(segment_of, live_paths(uri)) if s}


def segment_files(uri: str) -> dict[str, Path]:
    d = Path(uri) / INDEX_DIR / "v1"
    return {f.stem: f for f in d.glob("*.dpki")} if d.exists() else {}


def index_files(uri: str) -> dict[str, bytes]:
    root = Path(uri) / INDEX_DIR
    return {str(f.relative_to(root)): f.read_bytes() for f in root.rglob("*") if f.is_file()} if root.exists() else {}


def commit_entries(uri: str) -> set[str]:
    log = Path(uri) / "_delta_log"
    return {f.name for f in log.iterdir() if COMMIT_RE.match(f.name)} if log.exists() else set()


def check_stats(stats: Any, mode: str, label: str = "") -> None:
    """Invariants every upsert holds in its mode, whatever the data."""
    assert stats.pk_index_shadow_false_negatives == 0, f"[{label}] shadow false negative: {stats}"
    assert not stats.pk_index_write_failed, f"[{label}] segment write failed: {stats}"
    index_reads = (
        stats.files_index_hit,
        stats.files_index_skipped,
        stats.files_index_unknown,
        stats.pk_index_segments_read,
    )
    if mode in ("off", "write"):
        assert index_reads == (0, 0, 0, 0), f"[{label}] mode {mode} read the index: {stats}"
    if mode == "off":
        assert stats.pk_index_entries_written == 0 and stats.pk_index_learned_entries == 0, f"[{label}] {stats}"
    if mode != "shadow":
        assert stats.pk_index_shadow_false_positives == 0, f"[{label}] {stats}"


def assert_rows(got: list[tuple], want: list[tuple], label: str) -> None:
    if got != want:
        only_w = [r for r in want if r not in got][:5]
        only_g = [r for r in got if r not in want][:5]
        raise AssertionError(
            f"[{label}] content mismatch: expected {len(want)} rows, table has {len(got)}\n"
            f"  only expected: {only_w}\n"
            f"  only in table: {only_g}"
        )


def rows_of(uri: str) -> list[tuple]:
    return read_sorted(uri)[0]


def merge_across(uri: str, batch: pa.Table, primary_keys: list[str]) -> None:
    """delta-rs MERGE whose predicate is the key alone: no partition column."""
    evolve_schema(uri, batch)
    pred = " AND ".join(f"source.{k} = target.{k}" for k in primary_keys)
    (
        deltalake.DeltaTable(uri)
        .merge(source=batch, source_alias="source", target_alias="target", predicate=pred, streamed_exec=False)
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute()
    )


class Model:
    """Expected content: identity is (key, partition), or the key alone with `across`.

    A row with a NULL key part never matches, so it always inserts. An empty partition
    value is the NULL partition, as Delta stores it.
    """

    def __init__(self, primary_keys: list[str], across: bool) -> None:
        self.primary_keys = primary_keys
        self.across = across
        self.keyed: dict[tuple, dict] = {}
        self.unkeyed: list[dict] = []

    def apply(self, batch: pa.Table) -> None:
        for row in batch.to_pylist():
            if row.get(PARTITION_KEY) == "":
                row[PARTITION_KEY] = None
            key = tuple(row[k] for k in self.primary_keys)
            if any(v is None for v in key):
                self.unkeyed.append(row)
            elif self.across:
                self.keyed[key] = row
            else:
                self.keyed[(key, row.get(PARTITION_KEY))] = row

    def keys(self) -> set[tuple]:
        return set(self.keyed)

    def rows(self) -> list[tuple]:
        all_rows = list(self.keyed.values()) + self.unkeyed
        names = sorted({n for r in all_rows for n in r})
        out = [tuple(r.get(n) for n in names) for r in all_rows]
        out.sort(key=lambda r: tuple((v is None, str(v)) for v in r))
        return out


# --------------------------------------------------------------------------------------
# 1. Parity with delta-rs MERGE over the parity scenarios, in every mode
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def merge_reference(tmp_path_factory):
    """Content of each parity scenario's MERGE table after each batch, built once."""
    cache: dict[str, list[list[tuple]]] = {}

    def get(builder):
        scenario = builder()
        if scenario.name not in cache:
            uri = str(tmp_path_factory.mktemp(f"ref_{scenario.name}") / "merge")
            create_table(uri, scenario.initial, scenario.partitioned)
            states = []
            for i, raw in enumerate(scenario.batches):
                batch = dedupe_keep_last(raw, scenario.primary_keys, scenario.partition_key)
                merge_path(uri, batch, scenario.primary_keys, scenario.partition_key, {"batch_index": str(i)})
                states.append(rows_of(uri))
            cache[scenario.name] = states
        return scenario, cache[scenario.name]

    return get


@pytest.mark.parametrize("use_probe_cache", [True, False], ids=["probe_cache", "no_probe_cache"])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("builder", SCENARIOS, ids=[f.__name__[3:] for f in SCENARIOS])
def test_parity_with_merge(builder, mode, use_probe_cache, merge_reference, tmp_path):
    scenario, states = merge_reference(builder)
    uri = str(tmp_path / "upsert")
    create_table(uri, scenario.initial, scenario.partitioned)

    for i, raw in enumerate(scenario.batches):
        batch = dedupe_keep_last(raw, scenario.primary_keys, scenario.partition_key)
        stats = upsert_path(
            uri,
            batch,
            scenario.primary_keys,
            scenario.partition_key,
            {"batch_index": str(i)},
            pk_index=mode,
            use_probe_cache=use_probe_cache,
        )
        check_stats(stats, mode, f"{scenario.name}#{i}")
        assert_rows(rows_of(uri), states[i], f"{scenario.name}#{i} {mode}")

    if mode == "off":
        assert not (Path(uri) / INDEX_DIR).exists()
        assert not live_segments(uri), "mode off must keep v4 file names"


# --------------------------------------------------------------------------------------
# 2. The index lets a cold process skip files
# --------------------------------------------------------------------------------------

N_FILES = 6
ROWS_PER_FILE = 50


def interleaved_files(uri: str, parts: list[str | None], n_files: int = N_FILES) -> None:
    """`n_files` appends whose even ids interleave, so key statistics prune none of them."""
    partitioned = parts != [None]
    for f in range(n_files):
        ids = [2 * (j * n_files + f) for j in range(ROWS_PER_FILE)]
        append(uri, per_partition(ids, parts, 1), partitioned)


@pytest.mark.parametrize("use_probe_cache", [True, False], ids=["probe_cache", "no_probe_cache"])
@pytest.mark.parametrize("mode", ["write", "shadow", "on"])
@pytest.mark.parametrize("partitioned", [True, False], ids=["partitioned", "unpartitioned"])
def test_index_skips_files_with_cold_probe_cache(tmp_path, partitioned, mode, use_probe_cache):
    parts = ["p0", "p1"] if partitioned else [None]
    pk = PARTITION_KEY if partitioned else None
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")
    interleaved_files(uri_m, parts)
    interleaved_files(uri_u, parts)
    deltalite.clear_probe_cache()

    def step(batch, label):
        merge_path(uri_m, batch, ["id"], pk)
        stats = upsert_path(uri_u, batch, ["id"], pk, pk_index=mode, use_probe_cache=use_probe_cache)
        check_stats(stats, mode, label)
        assert_rows(rows_of(uri_u), rows_of(uri_m), label)
        return stats

    # A key of file 0: file 0 is rewritten with a written entry, the other files are
    # read in full without a hit and get learned entries.
    s1 = step(per_partition([2 * 25 * N_FILES], parts, 2), "update_file0")
    assert s1.files_probed == N_FILES * len(parts)
    assert s1.rows_updated == len(parts)
    if mode != "off":
        assert s1.pk_index_entries_written > 0
    if mode in ("shadow", "on"):
        assert s1.pk_index_learned_entries == (N_FILES - 1) * len(parts)

    # A cold process, and a key inside every file's range that no file holds.
    deltalite.clear_probe_cache()
    s2 = step(per_partition([2 * 25 * N_FILES + 1], parts, 3), "absent_key")
    assert s2.rows_inserted == len(parts) and s2.rows_updated == 0
    if mode == "write":
        assert s2.files_probed == N_FILES * len(parts)
    else:
        assert s2.files_index_skipped == N_FILES * len(parts), s2
        assert s2.files_index_unknown == 0 and s2.files_index_hit == 0, s2
        assert s2.pk_index_segments_read > 0
        assert s2.files_probed == (N_FILES * len(parts) if mode == "shadow" else 0), s2

    # Cold again: one key of file 1 (a learned entry) and one new key.
    deltalite.clear_probe_cache()
    s3 = step(per_partition([2 * 25 * N_FILES + 2, 2 * 25 * N_FILES + 3], parts, 4), "learned_hit")
    assert s3.rows_updated == len(parts) and s3.rows_inserted == len(parts)
    if mode == "on":
        assert s3.files_index_hit == len(parts) and s3.files_index_unknown == 0, s3
        assert s3.files_probed == 0, s3
    if mode == "shadow":
        assert s3.files_index_hit == len(parts) and s3.files_probed > 0, s3


def test_invalid_mode_raises(tmp_path):
    uri = str(tmp_path / "t")
    create_table(uri, kv([1], "p0", 1), True)
    t = deltalite.DeltaLiteTable.open(uri)
    with pytest.raises(ValueError, match="pk_index"):
        t.upsert(kv([1], "p0", 2), ["id"], PARTITION_KEY, pk_index="always")
    with pytest.raises(ValueError, match="pk_index"):
        t.compact(primary_keys=["id"], pk_index="always")


# --------------------------------------------------------------------------------------
# 3. Mixed writers: delta-rs MERGE and optimize, deltalite compact, checkpoints
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("clear_cache", [False, True], ids=["warm", "cold"])
def test_mixed_writers_match_merge_twin(tmp_path, clear_cache):
    parts = ["p0", "p1", "p2"]
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")
    initial = kv(list(range(300)), [parts[i % 3] for i in range(300)], 1)
    create_table(uri_m, initial, True)
    create_table(uri_u, initial, True)

    def src(ids, v):
        return kv(ids, [parts[i % 3] for i in ids], v)

    def live_keys(uri):
        tbl = deltalake.DeltaTable(uri).to_pyarrow_table(columns=["id", PARTITION_KEY])
        return set(zip(tbl["id"].to_pylist(), tbl[PARTITION_KEY].to_pylist()))

    def upsert(batch, label):
        if clear_cache:
            deltalite.clear_probe_cache()
        expected_updates = len(live_keys(uri_m) & set(zip(batch["id"].to_pylist(), batch[PARTITION_KEY].to_pylist())))
        merge_path(uri_m, batch, ["id"], PARTITION_KEY)
        stats = upsert_path(uri_u, batch, ["id"], PARTITION_KEY, pk_index="on")
        check_stats(stats, "on", label)
        assert stats.rows_updated == expected_updates, f"[{label}] a file holding a key was skipped: {stats}"
        return stats

    def merge_both(batch):
        merge_path(uri_m, batch, ["id"], PARTITION_KEY)
        merge_path(uri_u, batch, ["id"], PARTITION_KEY)

    def optimize_rs():
        deltalake.DeltaTable(uri_u).optimize.compact()

    def compact_dl():
        out = deltalite.DeltaLiteTable.open(uri_u).compact(primary_keys=["id"], pk_index="on")
        assert out["pk_index_write_failures"] == 0
        assert out["files_added"] == 0 or out["pk_index_entries_written"] > 0, out

    def checkpoint():
        deltalake.DeltaTable(uri_u).create_checkpoint()

    steps = [
        ("upsert_1", lambda: upsert(src(list(range(0, 60, 3)) + list(range(1000, 1010)), 2), "upsert_1")),
        ("merge_rs_1", lambda: merge_both(src(list(range(100, 160, 2)) + list(range(2000, 2012)), 3))),
        # Keys that only delta-rs-written (v4-named) files hold: they must be probed.
        ("upsert_2", lambda: upsert(src(list(range(2000, 2012)) + list(range(101, 111)), 4), "upsert_2")),
        ("optimize_rs", optimize_rs),
        ("upsert_3", lambda: upsert(src(list(range(5, 300, 7)) + list(range(3000, 3005)), 5), "upsert_3")),
        ("upsert_4", lambda: upsert(src(list(range(1, 50)), 6), "upsert_4")),
        ("compact_dl", compact_dl),
        ("checkpoint", checkpoint),
        ("upsert_5", lambda: upsert(src(list(range(0, 300, 11)) + list(range(2000, 2003)), 7), "upsert_5")),
        ("merge_rs_2", lambda: merge_both(src(list(range(250, 300)), 8))),
        ("upsert_6", lambda: upsert(src(list(range(240, 310)), 9), "upsert_6")),
        ("compact_dl_2", compact_dl),
        ("upsert_7", lambda: upsert(src(list(range(0, 3100, 13)), 10), "upsert_7")),
    ]
    for name, fn in steps:
        stats = fn()
        assert_rows(rows_of(uri_u), rows_of(uri_m), name)
        if name == "upsert_2":
            # The MERGE-written files have no entry yet.
            assert stats.files_index_unknown > 0 or stats.files_probe_cached > 0, stats


# --------------------------------------------------------------------------------------
# 4. Crash injection: SIGKILL around the segment PUT and the commit
# --------------------------------------------------------------------------------------

CRASH_PARTITIONS = [f"2026-08-{d:02d}" for d in range(1, 5)]
CRASH_ROWS = 4_000
CRASH_BATCH_ROWS = 500
CRASH_MD = {"run_uuid": "pk-crash", "batch_index": "0"}
POLL_S = 0.001
WORKER_TIMEOUT_S = 120
KILL_ATTEMPTS = 3

# The worker ends with os._exit: an interpreter that loaded deltalite and read through
# deltalake can stall in its shutdown, and the parent only needs the sentinel.
CRASH_WORKER = textwrap.dedent(
    """
    import os
    import sys
    sys.path.insert(0, {root!r})
    import pyarrow.parquet as pq
    from harness.common import upsert_path

    uri, batch_path = sys.argv[1], sys.argv[2]
    try:
        upsert_path(uri, pq.read_table(batch_path), ["id"], {pk!r}, {md!r}, max_parallel_partitions=1, pk_index="on")
    except Exception as e:
        print("FAILED", type(e).__name__, e, flush=True)
        os._exit(3)
    print("COMMITTED", flush=True)
    os._exit(0)
    """
).format(root=str(ROOT), pk=PARTITION_KEY, md=CRASH_MD)


@pytest.fixture(scope="module")
def pk_crash_template(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("pk_crash")
    uri = str(tmp / "base")
    initial = pa.concat_tables(
        gen_wide(uuid_ids(CRASH_ROWS, offset=i * CRASH_ROWS), p, seed=i, payload_size=1000, version=1)
        for i, p in enumerate(CRASH_PARTITIONS)
    )
    create_table(uri, initial, True)
    batch = pa.concat_tables(
        gen_wide(uuid_ids(CRASH_BATCH_ROWS, offset=i * CRASH_ROWS), p, seed=50 + i, payload_size=1000, version=2)
        for i, p in enumerate(CRASH_PARTITIONS)
    )
    batch_path = tmp / "batch.parquet"
    pq.write_table(batch, batch_path)
    worker = tmp / "worker.py"
    worker.write_text(CRASH_WORKER)

    control = str(tmp / "control")
    shutil.copytree(uri, control)
    upsert_path(control, batch, ["id"], PARTITION_KEY, CRASH_MD)
    yield {
        "base": uri,
        "batch": batch,
        "batch_path": str(batch_path),
        "worker": str(worker),
        "expected": rows_of(control),
    }
    shutil.rmtree(tmp, ignore_errors=True)


def data_files(uri: str) -> set[str]:
    root = Path(uri)
    return {str(f.relative_to(root)) for f in root.rglob("*.parquet") if "_delta_log" not in f.parts}


def run_worker_and_kill(uri: str, template: dict, trigger) -> dict:
    """Run the upsert in a subprocess; SIGKILL when `trigger(new_files, new_segments, new_commits)`."""
    before_files, before_segs, before_commits = data_files(uri), set(segment_files(uri)), commit_entries(uri)
    proc = subprocess.Popen(
        [sys.executable, template["worker"], uri, template["batch_path"]],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    killed = False
    t0 = time.perf_counter()
    try:
        while proc.poll() is None:
            if time.perf_counter() - t0 > WORKER_TIMEOUT_S:
                raise AssertionError("crash worker hung")
            new_files = data_files(uri) - before_files
            new_segs = set(segment_files(uri)) - before_segs
            new_commits = commit_entries(uri) - before_commits
            if trigger(new_files, new_segs, new_commits):
                proc.send_signal(signal.SIGKILL)
                killed = True
                break
            try:
                proc.wait(timeout=POLL_S)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if proc.poll() is None and not killed:
            proc.kill()
    out, err = proc.communicate(timeout=WORKER_TIMEOUT_S)
    return {
        "killed": killed,
        "returncode": proc.returncode,
        "stdout": out,
        "stderr": err,
        "new_files": data_files(uri) - before_files,
        "new_segments": set(segment_files(uri)) - before_segs,
        "new_commits": commit_entries(uri) - before_commits,
    }


def kill_after_segment_put(uri: str, template: dict) -> dict | None:
    """Kill once the attempt's segment exists, before its commit.

    The commit follows the segment PUT within a millisecond, too close for a polling
    parent. A read-only `_delta_log` makes the commit fail instead of landing, so the
    worker is killed while it retries or fails; either way the log never gains the entry.
    """
    log = Path(uri) / "_delta_log"
    mode = log.stat().st_mode
    log.chmod(0o555)
    try:
        res = run_worker_and_kill(uri, template, lambda files, segs, commits: bool(segs) and not commits)
    finally:
        log.chmod(mode)
    assert "COMMITTED" not in res["stdout"], res
    assert res["new_segments"], f"no segment was written before the commit: {res['stderr'][-2000:]}"
    assert not res["new_commits"]
    return res


def kill_mid_rewrite(uri: str, template: dict) -> dict | None:
    res = run_worker_and_kill(uri, template, lambda files, segs, commits: len(files) >= 1 and not commits)
    if not res["killed"] or res["new_commits"]:
        return None  # the commit won the race; retry on a fresh copy
    assert res["returncode"] == -signal.SIGKILL
    assert "COMMITTED" not in res["stdout"]
    return res


@pytest.mark.parametrize("phase", ["after_segment_put", "mid_rewrite"])
def test_crash_then_redeliver_and_gc(tmp_path, pk_crash_template, phase):
    if phase == "after_segment_put" and os.geteuid() == 0:
        pytest.skip("root ignores the read-only _delta_log that holds the commit back")
    kill = kill_after_segment_put if phase == "after_segment_put" else kill_mid_rewrite
    for attempt in range(KILL_ATTEMPTS):
        uri = str(tmp_path / f"{phase}_{attempt}")
        shutil.copytree(pk_crash_template["base"], uri)
        before_rows = rows_of(uri)
        before_version = deltalake.DeltaTable(uri).version()
        res = kill(uri, pk_crash_template)
        if res is not None:
            break
        shutil.rmtree(uri)
    else:
        pytest.fail(f"kill never landed in phase {phase} in {KILL_ATTEMPTS} attempts")

    # Nothing is visible: same version, same content.
    assert deltalake.DeltaTable(uri).version() == before_version
    assert_rows(rows_of(uri), before_rows, f"{phase}: after kill")
    orphans = set(segment_files(uri)) - live_segments(uri)
    if phase == "after_segment_put":
        assert res["new_segments"] <= orphans

    # Redeliver the same batch in this process, with a cold probe cache.
    deltalite.clear_probe_cache()
    stats = upsert_path(uri, pk_crash_template["batch"], ["id"], PARTITION_KEY, CRASH_MD, pk_index="on")
    check_stats(stats, "on", f"{phase}: redelivery")
    assert_rows(rows_of(uri), pk_crash_template["expected"], f"{phase}: redelivery")

    live = live_segments(uri)
    assert live, "the redelivery wrote no UUIDv8 data files"
    orphans = set(segment_files(uri)) - live
    assert orphans >= res["new_segments"], "a crashed attempt's segment is referenced by a live file"

    t = deltalite.DeltaLiteTable.open(uri)
    young = t.pk_index_gc()
    assert young["deleted"] == 0 and young["kept_young"] == len(orphans), young
    dry = t.pk_index_gc(min_age_hours=0, dry_run=True)
    assert dry["deleted"] == len(orphans) and dry["dry_run"], dry
    assert set(segment_files(uri)) == live | orphans, "a dry run deleted a segment"
    gc = t.pk_index_gc(min_age_hours=0)
    assert gc["deleted"] == len(orphans) and gc["errors"] == 0, gc
    assert gc["referenced"] == len(live), gc
    assert set(segment_files(uri)) == live, "gc deleted a referenced segment or kept an orphan"

    # A cold process still decides every file from the index after gc.
    deltalite.clear_probe_cache()
    again = upsert_path(uri, pk_crash_template["batch"], ["id"], PARTITION_KEY, CRASH_MD, pk_index="on")
    check_stats(again, "on", f"{phase}: second redelivery")
    assert again.files_index_unknown == 0 and again.files_probed == 0, again
    assert again.files_index_hit == len(CRASH_PARTITIONS), again
    assert_rows(rows_of(uri), pk_crash_template["expected"], f"{phase}: second redelivery")


def test_gc_leaves_unknown_objects_alone(tmp_path):
    uri = str(tmp_path / "t")
    create_table(uri, kv(list(range(20)), "p0", 1), True)
    upsert_path(uri, kv([1, 2], "p0", 2), ["id"], PARTITION_KEY, pk_index="on")
    stray = Path(uri) / INDEX_DIR / "v2" / "future.bin"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"from a later writer")
    note = Path(uri) / INDEX_DIR / "v1" / "notes.txt"
    note.write_bytes(b"not a segment")
    orphan = Path(uri) / INDEX_DIR / "v1" / f"{'0' * 21}.dpki"
    orphan.write_bytes(b"orphan")
    live = live_segments(uri)

    out = deltalite.DeltaLiteTable.open(uri).pk_index_gc(min_age_hours=0)
    assert out["deleted"] == 1 and out["errors"] == 0, out
    assert not orphan.exists() and stray.exists() and note.exists()
    assert set(segment_files(uri)) == live


# --------------------------------------------------------------------------------------
# 5. Concurrent writers through separate handles
# --------------------------------------------------------------------------------------


def test_concurrent_writers_match_commit_order(tmp_path):
    uri = str(tmp_path / "concurrent")
    parts = [f"p{i}" for i in range(4)]
    initial = kv(list(range(200)), [parts[i % 4] for i in range(200)], 0)
    create_table(uri, initial, True)

    def batches(writer: int, allowed: set[int]) -> list[pa.Table]:
        rng = random.Random(writer)
        out = []
        for b in range(8):
            ids = sorted({i for i in rng.sample(range(260), 60) if i % 4 in allowed})
            out.append(kv(ids, [parts[i % 4] for i in ids], writer * 1000 + b))
        return out

    plans = {"a": batches(1, {0, 1}), "b": batches(2, {1, 2})}  # both write p1
    committed: list[tuple[int, pa.Table]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    start = threading.Barrier(len(plans))

    def run(name: str) -> None:
        try:
            t = deltalite.DeltaLiteTable.open(uri)
            start.wait()
            for b in plans[name]:
                for _ in range(30):
                    try:
                        stats = t.upsert(b, ["id"], PARTITION_KEY, pk_index="on")
                        break
                    except deltalite.DeltaLiteCommitConflictError:
                        t.reload()
                else:
                    raise AssertionError("conflict retries exhausted")
                check_stats(stats, "on", name)
                with lock:
                    committed.append((stats.version, b))
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=run, args=(n,)) for n in plans]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors, errors

    versions = [v for v, _ in committed]
    assert len(set(versions)) == len(versions) == 16
    model = Model(["id"], across=False)
    model.apply(initial)
    for _, b in sorted(committed, key=lambda c: c[0]):
        model.apply(b)
    assert_rows(rows_of(uri), model.rows(), "concurrent")

    # A cold shadow upsert over every partition agrees with the probe.
    deltalite.clear_probe_cache()
    final = kv(list(range(0, 260, 5)), [parts[i % 4] for i in range(0, 260, 5)], 9999)
    stats = deltalite.DeltaLiteTable.open(uri).upsert(final, ["id"], PARTITION_KEY, pk_index="shadow")
    check_stats(stats, "shadow", "concurrent final")
    model.apply(final)
    assert_rows(rows_of(uri), model.rows(), "concurrent final")


# --------------------------------------------------------------------------------------
# 6. Interop: other readers, vacuum
# --------------------------------------------------------------------------------------


@pytest.fixture
def indexed_table(tmp_path):
    """A partitioned table written by deltalite with the index, and its model."""
    uri = str(tmp_path / "indexed")
    parts = ["p0", "p1", "p2"]
    model = Model(["id"], across=False)
    initial = kv(list(range(90)), [parts[i % 3] for i in range(90)], 0)
    create_table(uri, initial, True)
    model.apply(initial)
    for b in range(4):
        ids = list(range(b, 120, 4))
        batch = kv(ids, [parts[i % 3] for i in ids], b + 1)
        upsert_path(uri, batch, ["id"], PARTITION_KEY, pk_index="on")
        model.apply(batch)
    deltalite.DeltaLiteTable.open(uri).compact(primary_keys=["id"], pk_index="on")
    return uri, model


def test_deltalake_reads_uuidv8_files(indexed_table):
    uri, model = indexed_table
    paths = live_paths(uri)
    assert paths and all(segment_of(p) for p in paths), paths
    assert_rows(rows_of(uri), model.rows(), "deltalake read")
    for p in paths:
        pq.read_table(p)


def test_full_vacuum_keeps_the_index(indexed_table):
    uri, model = indexed_table
    before = index_files(uri)
    assert before
    old = time.time() - 30 * 24 * 3600
    for f in (Path(uri) / INDEX_DIR).rglob("*"):
        os.utime(f, (old, old))

    deltalake.DeltaTable(uri).vacuum(retention_hours=0, enforce_retention_duration=False, full=True, dry_run=False)
    assert index_files(uri) == before
    assert_rows(rows_of(uri), model.rows(), "after vacuum")

    deltalite.clear_probe_cache()
    stats = upsert_path(uri, kv([1001, 1004], ["p0", "p1"], 7), ["id"], PARTITION_KEY, pk_index="on")
    check_stats(stats, "on", "after vacuum")
    assert stats.files_index_unknown == 0 and stats.files_probed == 0, stats


def test_duckdb_delta_scan_reads_uuidv8_files(indexed_table):
    uri, model = indexed_table
    con = duckdb.connect()
    try:
        con.execute("INSTALL delta; LOAD delta;")
    except Exception as e:
        pytest.skip(f"DuckDB delta extension unavailable: {e}")
    got = con.execute(f"SELECT id, v, {PARTITION_KEY} FROM delta_scan('{uri}')").fetchall()
    want = sorted((r["id"], r["v"], r[PARTITION_KEY]) for r in model.keyed.values())
    assert sorted(got) == want


# --------------------------------------------------------------------------------------
# 7. Edge cases: key types, NULL key parts, partition values, schema changes
# --------------------------------------------------------------------------------------

_BASE_TS = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


@dataclass
class KeySpec:
    columns: list[tuple[str, pa.DataType, Any]]  # name, type, value of key number i

    @property
    def names(self) -> list[str]:
        return [c[0] for c in self.columns]

    def table(self, keys: list[int | None], part: str, v: int) -> pa.Table:
        cols = {name: pa.array([None if k is None else fn(k) for k in keys], typ) for name, typ, fn in self.columns}
        cols["v"] = pa.array([v] * len(keys), pa.int64())
        cols[PARTITION_KEY] = pa.array([part] * len(keys), pa.string())
        return pa.table(cols)


KEY_SPECS = {
    "string": KeySpec([("id", pa.string(), lambda i: f"k{i:05d}")]),
    "int64": KeySpec([("id", pa.int64(), lambda i: i)]),
    "int32": KeySpec([("id", pa.int32(), lambda i: i)]),
    "decimal": KeySpec([("id", pa.decimal128(18, 4), lambda i: decimal.Decimal(i) / 4)]),
    "timestamp_tz": KeySpec([("id", pa.timestamp("us", tz="UTC"), lambda i: _BASE_TS + dt.timedelta(seconds=i))]),
    "date": KeySpec([("id", pa.date32(), lambda i: dt.date(2000, 1, 1) + dt.timedelta(days=i))]),
    "binary": KeySpec([("id", pa.binary(), lambda i: f"b{i:05d}".encode())]),
    "composite": KeySpec([("id", pa.string(), lambda i: f"k{i // 3:05d}"), ("tenant", pa.int64(), lambda i: i % 3)]),
}


def _null_part_rows(spec: KeySpec, part: str, v: int) -> pa.Table:
    """Rows with a NULL in each key part in turn (the rest set): none of them match."""
    rows = []
    for null_col in spec.names:
        rows.append({n: (None if n == null_col else fn(7)) for n, _, fn in spec.columns})
    cols = {n: pa.array([r[n] for r in rows], typ) for n, typ, _ in spec.columns}
    cols["v"] = pa.array([v] * len(rows), pa.int64())
    cols[PARTITION_KEY] = pa.array([part] * len(rows), pa.string())
    return pa.table(cols)


@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("spec_name", list(KEY_SPECS))
def test_key_types_with_null_parts(tmp_path, spec_name, mode):
    spec = KEY_SPECS[spec_name]
    parts = ["p0", "p1"]
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")
    for uri in (uri_m, uri_u):
        for f in range(3):
            append(uri, pa.concat_tables(spec.table([2 * (j * 3 + f) for j in range(40)], p, 1) for p in parts), True)
    deltalite.clear_probe_cache()

    batches = [
        pa.concat_tables([spec.table([0, 6, 61, 63], "p0", 2), _null_part_rows(spec, "p0", 2)]),
        pa.concat_tables([spec.table([12, 61, 99], "p1", 3), spec.table([30, 65], "p0", 3)]),
        pa.concat_tables([_null_part_rows(spec, "p1", 4), spec.table([18, 24], "p1", 4)]),
    ]
    for i, batch in enumerate(batches):
        batch = dedupe_keep_last(batch, spec.names, PARTITION_KEY)
        deltalite.clear_probe_cache()
        merge_path(uri_m, batch, spec.names, PARTITION_KEY)
        stats = upsert_path(uri_u, batch, spec.names, PARTITION_KEY, pk_index=mode)
        check_stats(stats, mode, f"{spec_name}#{i}")
        assert stats.null_pk_rows == sum(1 for r in batch.to_pylist() if any(r[n] is None for n in spec.names))
        assert_rows(rows_of(uri_u), rows_of(uri_m), f"{spec_name}#{i}")
        if i == 2:  # batch 1 learned or rewrote every p1 file
            assert stats.files_index_unknown == 0, stats

    # Keys inside every file's range that no file holds: the index decides every file
    # alone, also the legacy files whose learned entries moved with a rewritten file.
    for i, key in enumerate([41, 43]):
        deltalite.clear_probe_cache()
        stats = upsert_path(uri_u, spec.table([key], "p0", 5), spec.names, PARTITION_KEY, pk_index=mode)
        check_stats(stats, mode, f"{spec_name} absent#{i}")
        assert stats.files_index_skipped > 0 and stats.files_index_hit == 0 and stats.rows_inserted == 1, stats
        assert stats.files_index_unknown == 0, (stats, stats.pk_index_fallbacks)
        if mode == "on":
            assert stats.files_probed == 0, stats


def test_learned_entries_survive_a_rewrite_of_their_segment_file(tmp_path):
    uri = str(tmp_path / "t")
    interleaved_files(uri, ["p0"], 3)

    # File 0 is rewritten into segment S1; S1 learns files 1 and 2.
    first = upsert_path(uri, kv([150], "p0", 2), ["id"], PARTITION_KEY, pk_index="on")
    assert first.pk_index_learned_entries == 2, first

    # Cold: S1 decides files 1 and 2, and the S1 file itself is rewritten into S2.
    deltalite.clear_probe_cache()
    second = upsert_path(uri, kv([156], "p0", 3), ["id"], PARTITION_KEY, pk_index="on")
    assert (second.files_index_hit, second.files_index_skipped, second.files_index_unknown) == (1, 2, 0), second

    # Cold: no live file names S1 any more.
    deltalite.clear_probe_cache()
    third = upsert_path(uri, kv([151], "p0", 4), ["id"], PARTITION_KEY, pk_index="on")
    assert third.files_index_unknown == 0 and third.files_probed == 0, (third, third.pk_index_fallbacks)


def test_float_key_disables_the_index(tmp_path):
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")
    initial = kv([0.5, 1.5, 2.5], "p0", 1, key_type=pa.float64())
    create_table(uri_m, initial, True)
    create_table(uri_u, initial, True)
    for v, ids in enumerate([[1.5, 3.5], [0.5, 4.5]], start=2):
        batch = kv(ids, "p0", v, key_type=pa.float64())
        merge_path(uri_m, batch, ["id"], PARTITION_KEY)
        deltalite.clear_probe_cache()
        stats = upsert_path(uri_u, batch, ["id"], PARTITION_KEY, pk_index="on")
        assert stats.pk_index_entries_written == 0 and stats.files_index_skipped == 0, stats
        assert_rows(rows_of(uri_u), rows_of(uri_m), f"float#{v}")
    assert not segment_files(uri_u) and not live_segments(uri_u)


HOSTILE_PARTITIONS = ["a/b", "k=v", "50%", "sp ace", "ünï©ødé", "%2F"]


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_hostile_and_null_partition_values(tmp_path, mode):
    uri = str(tmp_path / "hostile")
    parts: list[str | None] = [*HOSTILE_PARTITIONS, None]
    model = Model(["id"], across=False)
    for f in range(3):
        batch = per_partition([2 * (j * 3 + f) for j in range(20)], parts, 1)
        append(uri, batch, True)
        model.apply(batch)
    # The source names the NULL partition with an empty value; a NULL there is refused.
    src_parts = [*HOSTILE_PARTITIONS, ""]

    for i, ids in enumerate([[0, 3, 30], [6, 31, 33], [3, 12, 35]]):
        deltalite.clear_probe_cache()
        batch = per_partition(ids, src_parts, i + 2)
        stats = upsert_path(uri, batch, ["id"], PARTITION_KEY, pk_index=mode)
        check_stats(stats, mode, f"hostile#{i}")
        model.apply(batch)
        assert_rows(rows_of(uri), model.rows(), f"hostile#{i}")

    deltalite.clear_probe_cache()
    stats = upsert_path(uri, per_partition([37], src_parts, 9), ["id"], PARTITION_KEY, pk_index=mode)
    check_stats(stats, mode, "hostile absent")
    model.apply(per_partition([37], src_parts, 9))
    assert_rows(rows_of(uri), model.rows(), "hostile absent")
    assert stats.files_index_unknown == 0 and stats.files_index_skipped > 0, stats
    if mode == "on":
        assert stats.files_probed == 0, stats


def test_null_partition_value_in_source_is_refused(tmp_path):
    uri = str(tmp_path / "t")
    create_table(uri, kv([1], "p0", 1), True)
    with pytest.raises(deltalite.DeltaLiteError, match="NULL"):
        upsert_path(uri, kv([1], None, 2), ["id"], PARTITION_KEY, pk_index="on")


def test_schema_evolution_keeps_the_index(tmp_path):
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")
    for uri in (uri_m, uri_u):
        interleaved_files(uri, ["p0"], 3)
    first = kv([0, 7], "p0", 2)
    evolved = kv([2, 9], "p0", 3).append_column("note", pa.array(["x", "y"], pa.string()))
    for i, batch in enumerate([first, evolved]):
        merge_path(uri_m, batch, ["id"], PARTITION_KEY)
        stats = upsert_path(uri_u, batch, ["id"], PARTITION_KEY, pk_index="on")
        check_stats(stats, "on", f"evolve#{i}")
        assert_rows(rows_of(uri_u), rows_of(uri_m), f"evolve#{i}")

    deltalite.clear_probe_cache()
    batch = kv([11], "p0", 4).append_column("note", pa.array(["z"], pa.string()))
    merge_path(uri_m, batch, ["id"], PARTITION_KEY)
    stats = upsert_path(uri_u, batch, ["id"], PARTITION_KEY, pk_index="on")
    assert stats.files_index_unknown == 0 and stats.files_probed == 0 and stats.files_index_skipped > 0, stats
    assert_rows(rows_of(uri_u), rows_of(uri_m), "evolve absent")


def _widen_key_to_int64(uri: str) -> None:
    """Commit a metaData action whose `id` is `long` instead of `integer`; files stay."""
    log = Path(uri) / "_delta_log"
    metadata = None
    for f in sorted(log.glob("*.json")):
        for line in f.read_text().splitlines():
            action = json.loads(line)
            if "metaData" in action:
                metadata = action["metaData"]
    assert metadata is not None
    schema = json.loads(metadata["schemaString"])
    for field in schema["fields"]:
        if field["name"] == "id":
            assert field["type"] == "integer"
            field["type"] = "long"
    metadata["schemaString"] = json.dumps(schema)
    version = deltalake.DeltaTable(uri).version() + 1
    (log / f"{version:020d}.json").write_text(json.dumps({"metaData": metadata}) + "\n")


def test_key_widened_int32_to_int64_keeps_the_index(tmp_path):
    uri = str(tmp_path / "widen")
    model = Model(["id"], across=False)
    for f in range(3):
        batch = kv([2 * (j * 3 + f) for j in range(30)], "p0", 1, key_type=pa.int32())
        append(uri, batch, True)
        model.apply(batch)
    first = kv([0, 31], "p0", 2, key_type=pa.int32())
    stats = upsert_path(uri, first, ["id"], PARTITION_KEY, pk_index="on")
    model.apply(first)
    assert stats.pk_index_learned_entries == 2, stats

    _widen_key_to_int64(uri)
    assert deltalake.DeltaTable(uri).schema().to_arrow().field("id").type == pa.int64()

    deltalite.clear_probe_cache()
    absent = kv([33], "p0", 3)
    stats = upsert_path(uri, absent, ["id"], PARTITION_KEY, pk_index="on")
    check_stats(stats, "on", "widened absent")
    model.apply(absent)
    assert stats.files_index_skipped > 0 and stats.files_index_unknown == 0 and stats.files_probed == 0, stats

    deltalite.clear_probe_cache()
    update = kv([2, 4, 35], "p0", 4)
    stats = upsert_path(uri, update, ["id"], PARTITION_KEY, pk_index="shadow")
    check_stats(stats, "shadow", "widened update")
    model.apply(update)
    assert stats.files_index_hit == 2 and stats.rows_updated == 2, stats
    assert_rows(rows_of(uri), model.rows(), "widened")


def test_changed_primary_key_ignores_the_index(tmp_path):
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")

    def src(ids, tenants, v):
        return kv(ids, "p0", v).append_column("tenant", pa.array(tenants, pa.int64()))

    initial = src(list(range(0, 60, 2)), [i % 2 for i in range(30)], 1)
    create_table(uri_m, initial, True)
    create_table(uri_u, initial, True)
    first = src([0, 2, 61], [0, 1, 1], 2)
    merge_path(uri_m, first, ["id"], PARTITION_KEY)
    upsert_path(uri_u, first, ["id"], PARTITION_KEY, pk_index="on")

    for i, batch in enumerate([src([0, 2, 4, 63], [0, 0, 0, 0], 3), src([4, 6, 65], [0, 1, 0], 4)]):
        deltalite.clear_probe_cache()
        merge_path(uri_m, batch, ["id", "tenant"], PARTITION_KEY)
        stats = upsert_path(uri_u, batch, ["id", "tenant"], PARTITION_KEY, pk_index="shadow")
        check_stats(stats, "shadow", f"new_pk#{i}")
        assert_rows(rows_of(uri_u), rows_of(uri_m), f"new_pk#{i}")
        if i == 0:
            # Every live entry carries the old key signature.
            assert stats.files_index_hit == 0 and stats.files_index_skipped == 0, stats
            assert stats.files_index_unknown > 0, stats


# --------------------------------------------------------------------------------------
# 8. Phase 2: match across partitions vs a key-only MERGE
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("use_probe_cache", [True, False], ids=["probe_cache", "no_probe_cache"])
@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_match_across_partitions_parity(tmp_path, mode, use_probe_cache):
    parts = [f"p{i}" for i in range(4)]
    uri_m, uri_u = str(tmp_path / "merge"), str(tmp_path / "upsert")
    initial = kv(list(range(120)), [parts[i % 4] for i in range(120)], 0)
    create_table(uri_m, initial, True)
    create_table(uri_u, initial, True)

    def moved(ids, shift, v):
        return kv(ids, [parts[(i + shift) % 4] for i in ids], v)

    batches = [
        # Moves, in-place updates and inserts.
        pa.concat_tables([moved(list(range(0, 20)), 1, 1), moved(list(range(40, 60)), 0, 1), moved([200, 201], 0, 1)]),
        # Move some back, NULL keys insert.
        pa.concat_tables([moved(list(range(0, 10)), 0, 2), kv([None, None], ["p0", "p3"], 2)]),
        # Every key of p3 moves away: p3 only loses rows.
        moved([i for i in range(120) if i % 4 == 3] + [201], 2, 3),
        # Keys inserted by the batches above move again.
        moved([200, 201, 5, 6], 3, 4),
    ]
    for i, batch in enumerate(batches):
        if not use_probe_cache:
            deltalite.clear_probe_cache()
        merge_across(uri_m, batch, ["id"])
        stats = upsert_path(
            uri_u,
            batch,
            ["id"],
            PARTITION_KEY,
            pk_index=mode,
            use_probe_cache=use_probe_cache,
            match_across_partitions=True,
        )
        check_stats(stats, mode, f"across#{i}")
        assert_rows(rows_of(uri_u), rows_of(uri_m), f"across#{i} {mode}")
        if i == 2:
            assert stats.partitions_matched_only >= 1, stats


# --------------------------------------------------------------------------------------
# 9. Randomised sequences
# --------------------------------------------------------------------------------------

SEEDS = int(os.environ.get("DELTALITE_PK_INDEX_SEEDS", "50"))
TWIN_SEEDS = int(os.environ.get("DELTALITE_PK_INDEX_TWIN_SEEDS", "4"))
STEPS = 40


@pytest.mark.parametrize("seed", range(SEEDS))
def test_random_sequence(tmp_path, seed):
    rng = random.Random(seed)
    partitioned = seed % 5 != 4
    across = partitioned and seed % 2 == 1
    pk = PARTITION_KEY if partitioned else None
    parts = [f"p{i}" for i in range(4)]
    uri = str(tmp_path / "upsert")
    twin = str(tmp_path / "merge") if seed < TWIN_SEEDS else None
    model = Model(["id"], across=across or not partitioned)
    next_id = 0

    def fresh_ids(n):
        nonlocal next_id
        next_id += n
        return list(range(next_id - n, next_id))

    def gen_batch(v: int) -> pa.Table:
        ids, ps, used = [], [], set()
        existing = sorted(model.keys(), key=str)
        for _ in range(rng.randint(1, 30)):
            r = rng.random()
            if r < 0.05:
                ids.append(None)
                ps.append(rng.choice(parts))
                continue
            if r < 0.55 and existing:
                key = rng.choice(existing)
                i, p = (key[0], None) if model.across else (key[0][0], key[1])
                if i in used:
                    continue
                if p is None or rng.random() < 0.15:  # a move (or a second row) to another partition
                    p = rng.choice(parts)
            else:
                i, p = fresh_ids(1)[0], rng.choice(parts)
            used.add(i)
            ids.append(i)
            ps.append(p)
        return kv(ids, ps, v)

    def apply_twin(batch, reference_uri):
        if across:
            merge_across(reference_uri, batch, ["id"])
        else:
            merge_path(reference_uri, batch, ["id"], pk)

    initial = kv(fresh_ids(60), [rng.choice(parts) for _ in range(60)], 0)
    create_table(uri, initial, partitioned)
    if twin:
        create_table(twin, initial, partitioned)
    model.apply(initial)
    index_decided = 0

    for step in range(STEPS):
        label = f"seed {seed} step {step}"
        r = rng.random()
        if r < 0.72:
            batch = gen_batch(step + 1)
            mode = rng.choice(["on", "on", "shadow"])
            stats = upsert_path(
                uri,
                batch,
                ["id"],
                pk,
                pk_index=mode,
                use_probe_cache=rng.random() < 0.7,
                match_across_partitions=across,
            )
            check_stats(stats, mode, label)
            index_decided += stats.files_index_skipped + stats.files_index_hit
            model.apply(batch)
            if twin:
                apply_twin(batch, twin)
        elif r < 0.77:
            # The delta-rs fallback writer on the deltalite table itself.
            batch = gen_batch(step + 1)
            apply_twin(batch, uri)
            model.apply(batch)
            if twin:
                apply_twin(batch, twin)
        elif r < 0.84:
            out = deltalite.DeltaLiteTable.open(uri).compact(primary_keys=["id"], pk_index=rng.choice(["on", "write"]))
            assert out["pk_index_write_failures"] == 0, out
        elif r < 0.89:
            deltalake.DeltaTable(uri).optimize.compact()
        elif r < 0.93:
            deltalake.DeltaTable(uri).create_checkpoint()
        else:
            deltalite.clear_probe_cache()
        assert_rows(rows_of(uri), model.rows(), label)
        if twin:
            assert_rows(rows_of(twin), model.rows(), f"{label} (merge twin vs model)")

    assert index_decided > 0, "the sequence never exercised an index decision"

    # A cold shadow pass over every key still agrees with the probe.
    deltalite.clear_probe_cache()
    keys = sorted(model.keys(), key=str)[:200]
    if keys:
        ids = [k[0] if model.across else k[0][0] for k in keys]
        batch = kv(ids, [model.keyed[k][PARTITION_KEY] for k in keys], 10_000)
        stats = upsert_path(uri, batch, ["id"], pk, pk_index="shadow", match_across_partitions=across)
        check_stats(stats, "shadow", f"seed {seed} final")
        model.apply(batch)
        assert_rows(rows_of(uri), model.rows(), f"seed {seed} final")
