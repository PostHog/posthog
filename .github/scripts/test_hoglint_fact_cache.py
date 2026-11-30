import os
import stat
import errno
import shutil
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from hoglint_fact_cache import MIRROR_WORKFLOW_PATH, ArtifactMirror, FactCache, FactCacheError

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
    master_root, master_staging = tmp_path / "master", tmp_path / "master-staging"
    pr_root, pr_staging = tmp_path / "pr", tmp_path / "pr-staging"
    with closing(fill_fact_database(master_root / "facts" / DATABASE, rows=200)):
        (master_root / "facts" / f"{DATABASE}.corrupt-1700000000").write_bytes(b"moved aside")
        (master_root / "facts" / f"{DATABASE}.opened").touch()
        assert (master_root / "facts" / f"{DATABASE}-wal").stat().st_size > 0

        FactCache(master_root, master_staging).stage()

    archive = Path(shutil.make_archive(str(tmp_path / "artifact"), "zip", root_dir=master_staging))
    pr_cache = FactCache(pr_root, pr_staging)
    pr_cache.unpack(archive)
    installed = pr_cache.install()

    assert installed == [pr_root / "facts" / DATABASE]
    assert row_count(pr_root / "facts" / DATABASE) == 200


def member(name: str, *, mode: int = stat.S_IFREG | 0o644) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = mode << 16
    return info


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([(member(f"../{DATABASE}"), b"facts")], id="parent directory"),
        pytest.param([(member(f"facts/../../{DATABASE}"), b"facts")], id="traversal inside facts"),
        pytest.param([(member("{outside}/" + DATABASE), b"facts")], id="absolute path"),
        pytest.param([(member(f"facts/{DATABASE}", mode=stat.S_IFLNK | 0o777), "{outside}/" + DATABASE)], id="symlink"),
        pytest.param(
            [(member(f"facts/{DATABASE}"), b"facts"), (member(".github/scripts/hoglint_fact_cache.py"), b"run me")],
            id="script next to a database",
        ),
        pytest.param([(member(f"facts/{DATABASE}"), b"x" * 2048)], id="over the size cap"),
    ],
)
def test_archive_with_a_member_stage_never_writes_is_rejected_whole(tmp_path: Path, members) -> None:
    outside = tmp_path / "outside"
    archive = tmp_path / "artifact.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for info, data in members:
            info.filename = info.filename.replace("{outside}", str(outside))
            bundle.writestr(info, data.replace("{outside}", str(outside)) if isinstance(data, str) else data)
    cache = FactCache(tmp_path / "pr", tmp_path / "pr-staging")

    with pytest.raises(FactCacheError):
        cache.unpack(archive, max_bytes=1024)

    assert files_in(tmp_path / "pr-staging" / "facts") == []
    assert not outside.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["artifact.zip"]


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


def mirror_run(run_id: int, **overrides: object) -> dict[str, object]:
    run: dict[str, object] = {
        "id": run_id,
        "path": MIRROR_WORKFLOW_PATH,
        "head_branch": "master",
        "event": "schedule",
        "conclusion": "success",
        "head_repository": {"id": 1},
        "repository": {"id": 1},
    }
    return run | overrides


@pytest.mark.parametrize(
    "newest_run,expected",
    [
        pytest.param(mirror_run(2), 20, id="mirror run on master"),
        pytest.param(mirror_run(2, event="workflow_dispatch"), 20, id="dispatched on master"),
        pytest.param(mirror_run(2, head_branch="feature"), 10, id="branch run"),
        pytest.param(mirror_run(2, event="pull_request"), 10, id="pull request run"),
        pytest.param(mirror_run(2, head_repository={"id": 2}), 10, id="fork named master"),
        pytest.param(mirror_run(2, path=".github/workflows/other.yml"), 10, id="other workflow"),
        pytest.param(mirror_run(2, conclusion="failure"), 10, id="failed mirror run"),
    ],
)
def test_pull_requests_read_only_the_artifact_a_master_mirror_run_wrote(newest_run, expected: int) -> None:
    artifacts = [
        {
            "id": 20,
            "name": "hoglint-facts",
            "expired": False,
            "created_at": "2026-11-30T12:00:00Z",
            "workflow_run": {"id": 2},
        },
        {
            "id": 10,
            "name": "hoglint-facts",
            "expired": False,
            "created_at": "2026-11-30T09:00:00Z",
            "workflow_run": {"id": 1},
        },
        {
            "id": 5,
            "name": "hoglint-facts",
            "expired": True,
            "created_at": "2026-11-30T15:00:00Z",
            "workflow_run": {"id": 1},
        },
    ]

    assert ArtifactMirror.newest_artifact_id([newest_run, mirror_run(1)], artifacts) == expected
