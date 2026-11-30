import os
import errno
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hoglint_fact_cache import FactCache

DATABASE = "bd7a09dcc21953c4-l6.sqlite"


def fill_fact_database(path: Path, rows: int) -> sqlite3.Connection:
    """A WAL database like Hoglint's, left open so its rows stay in the `-wal` file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA wal_autocheckpoint = 0")
    connection.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, body BLOB NOT NULL)")
    with connection:
        connection.executemany("INSERT INTO facts (body) VALUES (?)", [(bytes([n % 256]) * 2000,) for n in range(rows)])
    return connection


def row_count(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT count(*) FROM facts").fetchone()[0]


def files_in(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []


def test_master_store_reaches_a_fresh_root_with_the_rows_still_in_its_wal(tmp_path: Path) -> None:
    master_root, staging, pr_root = tmp_path / "master", tmp_path / "staging", tmp_path / "pr"
    with closing(fill_fact_database(master_root / "facts" / DATABASE, rows=200)):
        (master_root / "facts" / f"{DATABASE}.corrupt-1700000000").write_bytes(b"moved aside")
        (master_root / "facts" / f"{DATABASE}.opened").touch()
        assert (master_root / "facts" / f"{DATABASE}-wal").stat().st_size > 0

        FactCache(master_root, staging).stage()

    assert sorted(path.name for path in (staging / "facts").iterdir()) == [DATABASE]
    installed = FactCache(pr_root, staging).install()

    assert installed == [pr_root / "facts" / DATABASE]
    assert row_count(pr_root / "facts" / DATABASE) == 200


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda data: data[: len(data) // 2], id="truncated"),
        pytest.param(lambda data: data[:4096] + b"\xff" * (len(data) - 4096), id="pages overwritten"),
        pytest.param(lambda data: b"not sqlite" * 100, id="not a database"),
    ],
)
def test_damaged_restore_is_dropped_and_leaves_the_root_cold(tmp_path: Path, damage) -> None:
    master_root, staging, pr_root = tmp_path / "master", tmp_path / "staging", tmp_path / "pr"
    with closing(fill_fact_database(master_root / "facts" / DATABASE, rows=200)):
        FactCache(master_root, staging).stage()
    staged = staging / "facts" / DATABASE
    staged.write_bytes(damage(staged.read_bytes()))

    installed = FactCache(pr_root, staging).install()

    assert installed == []
    assert files_in(pr_root / "facts") == []


def test_copy_that_fails_halfway_leaves_no_live_database(tmp_path: Path, monkeypatch) -> None:
    master_root, staging, pr_root = tmp_path / "master", tmp_path / "staging", tmp_path / "pr"
    with closing(fill_fact_database(master_root / "facts" / DATABASE, rows=200)):
        FactCache(master_root, staging).stage()

    def rename_across_filesystems(source, target) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def copy_until_the_disk_is_full(source, target, *args, **kwargs) -> None:
        Path(target).write_bytes(Path(source).read_bytes()[:512])
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "rename", rename_across_filesystems)
    monkeypatch.setattr(shutil, "copyfile", copy_until_the_disk_is_full)
    installed = FactCache(pr_root, staging).install()

    assert installed == []
    assert files_in(pr_root / "facts") == []


@pytest.mark.parametrize("existing", [DATABASE, f"{DATABASE}-wal"])
def test_install_never_replaces_a_database_the_job_already_has(tmp_path: Path, existing: str) -> None:
    master_root, staging, pr_root = tmp_path / "master", tmp_path / "staging", tmp_path / "pr"
    with closing(fill_fact_database(master_root / "facts" / DATABASE, rows=10)):
        FactCache(master_root, staging).stage()
    (pr_root / "facts").mkdir(parents=True)
    (pr_root / "facts" / existing).write_bytes(b"the job's own")

    installed = FactCache(pr_root, staging).install()

    assert installed == []
    assert (pr_root / "facts" / existing).read_bytes() == b"the job's own"
