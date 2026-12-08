import sys
import json
import subprocess
from pathlib import Path

import pytest

from master_schema_cache import MasterSchemaCache, main


def git(repository: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repository), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Schema check")
    git(tmp_path, "config", "user.email", "schema-check@example.com")
    git(tmp_path, "config", "core.hooksPath", "/dev/null")
    for filename, content in {
        "posthog/migrations/0001_initial.py": "initial = True",
        "posthog/migrations/0002_squashed.py": "replaces = [('posthog', '0001_initial')]",
        "posthog/clickhouse/migrations/0001_initial.py": "initial = True",
        "uv.lock": "version = 1",
        "docker-compose.base.yml": "services:\n    db:\n        image: postgres:15\n",
        "products/db_routing.yaml": "{}",
        "posthog/product_db_config.py": "config = {}",
        "posthog/product_db_router.py": "router = None",
        ".depot/workflows/ci-backend.yml": "env:\n    SCHEMA_CACHE_EPOCH: 'v2' # bump to abandon cached dumps\n",
    }.items():
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "baseline")
    git(tmp_path, "config", "uploadpack.allowFilter", "true")
    git(tmp_path, "remote", "add", "origin", str(tmp_path))
    return tmp_path


def test_key_matches_the_shell_key_other_workflows_restore(repository: Path) -> None:
    assert (
        MasterSchemaCache(repository).key(epoch="v2")
        == "posthog-schema-mig-v2-52d5a77f1c27d98c132143f281c4cde90dd58d74"
    )


@pytest.mark.parametrize(
    "filename,content,keep",
    [
        pytest.param(None, "", True, id="identical-schema-inputs"),
        pytest.param("posthog/migrations/0003_column.py", "new_column = True", True, id="added-column"),
        pytest.param("posthog/migrations/0001_initial.py", None, False, id="reverted-migration"),
        pytest.param("posthog/migrations/0002_squashed.py", "replaces = []", False, id="retired-squash"),
        pytest.param("products/db_routing.yaml", "new_product: separate", False, id="routing-change"),
        pytest.param(
            "docker-compose.base.yml", "services:\n    db:\n        image: postgres:16\n", False, id="postgres-change"
        ),
        pytest.param(
            "docker-compose.base.yml",
            "services:\n    db:\n        image: postgres:15\n    redis:\n        image: redis:7\n",
            True,
            id="unrelated-compose-change",
        ),
        pytest.param("uv.lock", "version = 2", False, id="dependency-change"),
        pytest.param("posthog/models.py", "unrelated = True", True, id="unrelated-source-change"),
        pytest.param("posthog/clickhouse/migrations/0001_initial.py", "changed = True", True, id="clickhouse-change"),
    ],
)
def test_validate_keeps_only_compatible_dumps(
    repository: Path, filename: str | None, content: str | None, keep: bool
) -> None:
    source = git(repository, "rev-parse", "HEAD")
    if filename is not None:
        path = repository / filename
        if content is None:
            path.unlink()
        else:
            path.write_text(content)
    git(repository, "add", ".")
    git(repository, "commit", "--allow-empty", "-qm", "checkout")
    dump = repository / "schema.sql.gz"
    dump.write_text("cached dump")

    assert MasterSchemaCache(repository).validate(key=f"posthog-schema-master-{source}", epoch="v2", dump=dump) is keep
    assert dump.exists() is keep


@pytest.mark.parametrize(
    "key,epoch",
    [
        pytest.param("posthog-schema-mig-v2-unmerged", "v2", id="unmerged-pr-cache"),
        pytest.param(f"posthog-schema-master-{'f' * 40}", "v2", id="unavailable-source"),
        pytest.param(None, "v3", id="different-epoch"),
    ],
)
def test_validate_discards_unusable_snapshots(repository: Path, key: str | None, epoch: str) -> None:
    if key is None:
        key = f"posthog-schema-master-{git(repository, 'rev-parse', 'HEAD')}"
    dump = repository / "schema.sql.gz"
    dump.write_text("cached dump")

    assert MasterSchemaCache(repository).validate(key=key, epoch=epoch, dump=dump) is False
    assert not dump.exists()


def test_validate_fetches_source_in_shallow_checkout(repository: Path, tmp_path: Path) -> None:
    source = git(repository, "rev-parse", "HEAD")
    (repository / "posthog/migrations/0003_column.py").write_text("new_column = True")
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "add column")
    checkout = tmp_path / "checkout"
    git(repository, "clone", "-q", "--depth=1", repository.as_uri(), str(checkout))
    dump = repository / "schema.sql.gz"
    dump.write_text("cached dump")

    assert MasterSchemaCache(checkout).validate(key=f"posthog-schema-master-{source}", epoch="v2", dump=dump) is True
    assert dump.exists()
    assert "promisor" not in git(checkout, "config", "--list", "--local")


def commit_schema_key(repository: Path, files: dict[str, str]) -> str | None:
    for filename, content in files.items():
        (repository / filename).write_text(content)
    git(repository, "add", ".")
    git(repository, "commit", "--allow-empty", "-qm", "change")
    return MasterSchemaCache(repository).key(epoch="v2")


@pytest.mark.parametrize(
    "first_change,usable_older_sets",
    [
        pytest.param({"posthog/migrations/0003_column.py": "column = True"}, 3, id="forward-only-history"),
        pytest.param({"uv.lock": "version = 2"}, 2, id="stops-before-dependency-change"),
        pytest.param({"posthog/migrations/0001_initial.py": "edited = True"}, 2, id="stops-before-edited-migration"),
    ],
)
def test_ancestor_keys_list_older_compatible_migration_sets_newest_first(
    repository: Path, first_change: dict[str, str], usable_older_sets: int
) -> None:
    older_sets = [MasterSchemaCache(repository).key(epoch="v2")]
    older_sets.append(commit_schema_key(repository, first_change))
    commit_schema_key(repository, {"posthog/models.py": "unrelated = True"})
    older_sets.append(commit_schema_key(repository, {"posthog/migrations/0004_index.py": "index = True"}))
    commit_schema_key(repository, {"posthog/clickhouse/migrations/0001_initial.py": "changed = True"})
    commit_schema_key(repository, {"posthog/migrations/0005_table.py": "table = True"})

    ancestors = MasterSchemaCache(repository).ancestor_keys(revision="HEAD", epoch="v2", limit=5)

    assert ancestors == older_sets[::-1][:usable_older_sets]


def test_ancestor_keys_stop_at_the_limit(repository: Path) -> None:
    sets = [
        commit_schema_key(repository, {f"posthog/migrations/000{number}_step.py": f"step = {number}"})
        for number in range(3, 7)
    ]

    assert MasterSchemaCache(repository).ancestor_keys(revision="HEAD", epoch="v2", limit=2) == [sets[2], sets[1]]


def test_ancestor_keys_stop_at_the_shallow_boundary(repository: Path, tmp_path: Path) -> None:
    commit_schema_key(repository, {"posthog/migrations/0003_column.py": "column = True"})
    newest_older_set = commit_schema_key(repository, {"posthog/migrations/0004_index.py": "index = True"})
    commit_schema_key(repository, {"posthog/migrations/0005_table.py": "table = True"})
    checkout = tmp_path / "checkout"
    git(repository, "clone", "-q", "--depth=2", repository.as_uri(), str(checkout))

    assert MasterSchemaCache(checkout).ancestor_keys(revision="HEAD", epoch="v2", limit=7) == [newest_older_set]


def test_ancestor_keys_command_runs_without_pyyaml(repository: Path) -> None:
    baseline = MasterSchemaCache(repository).key(epoch="v2")
    commit_schema_key(repository, {"posthog/migrations/0003_column.py": "column = True"})
    script = Path(__file__).with_name("master_schema_cache.py")
    command = f"""
import runpy, sys
sys.modules["yaml"] = None
sys.argv = ["master_schema_cache.py", "--repository", {str(repository)!r}, "--epoch", "v2",
            "ancestor-keys", "--revision", "HEAD", "--limit", "7"]
runpy.run_path({str(script)!r}, run_name="__main__")
"""

    result = subprocess.run([sys.executable, "-I", "-c", command], capture_output=True, text=True, check=True)

    assert result.stdout.splitlines() == [baseline]


@pytest.fixture
def scratch(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("scratch")


def run_command(monkeypatch: pytest.MonkeyPatch, scratch: Path, repository: Path, *args: str) -> dict[str, str]:
    outputs = scratch / "github-output"
    outputs.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setattr(
        sys, "argv", ["master_schema_cache.py", "--repository", str(repository), "--epoch", "v2", *args]
    )
    main()
    return dict(line.split("=", 1) for line in outputs.read_text().splitlines())


@pytest.mark.parametrize(
    "change,kept", [pytest.param("column = True", "true", id="kept"), pytest.param(None, "false", id="discarded")]
)
def test_validate_command_reports_whether_it_kept_the_dump(
    repository: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch, change: str | None, kept: str
) -> None:
    source = git(repository, "rev-parse", "HEAD")
    if change is None:
        commit_schema_key(repository, {"uv.lock": "version = 2"})
    else:
        commit_schema_key(repository, {"posthog/migrations/0003_column.py": change})
    dump = repository / "schema.sql.gz"
    dump.write_text("cached dump")

    outputs = run_command(
        monkeypatch,
        scratch,
        repository,
        "validate",
        "--dump",
        str(dump),
        "--cache-key",
        f"posthog-schema-master-{source}",
    )

    assert outputs == {"kept": kept}


MIRROR_RUN = {
    "path": ".github/workflows/ci-backend-schema-mirror.yml",
    "event": "schedule",
    "head_branch": "master",
    "head_repository": {"id": 1},
    "repository": {"id": 1},
}


def mirror_run(source: str | None, *, marker: str = "{source}-{dump}", expired: bool = False, **run: object) -> dict:
    return {"source": source, "marker": marker, "expired": expired, **MIRROR_RUN, **run}


def write_listing(directory: Path, runs: list[dict]) -> Path:
    directory.mkdir()
    listed = []
    for number, run in enumerate(runs):
        run_id, dump_id = 100 + number, 9000 + number
        source, marker, expired = run.pop("source"), run.pop("marker"), run.pop("expired")
        listed.append({"id": run_id, "created_at": f"2026-12-08T09:{59 - number:02d}:00Z", **run})
        artifacts = []
        if source is not None:
            artifacts.append({"id": dump_id, "name": "migrated-schema", "expired": expired})
            if marker:
                name = f"migrated-schema-mirrored-{marker.format(source=source, dump=dump_id)}"
                artifacts.append({"id": dump_id + 500, "name": name, "expired": False})
        (directory / f"artifacts-{run_id}.json").write_text(json.dumps({"artifacts": artifacts}))
    (directory / "runs.json").write_text(json.dumps({"workflow_runs": listed}))
    return directory


@pytest.mark.parametrize(
    "newest_source,newest_run,limit",
    [
        pytest.param("newer", {}, 8, id="skips-dump-newer-than-checkout"),
        pytest.param(None, {}, 1, id="ticks-that-mirrored-nothing-leave-the-limit"),
        pytest.param("checkout", {"event": "pull_request"}, 8, id="skips-pull-request-run"),
        pytest.param("checkout", {"head_repository": {"id": 2}}, 8, id="skips-fork-run"),
        pytest.param("checkout", {"event": "workflow_dispatch"}, 8, id="skips-dispatch-run"),
        pytest.param("checkout", {"path": ".github/workflows/ci-backend.yml"}, 8, id="skips-other-workflow"),
        pytest.param("checkout", {"marker": ""}, 8, id="skips-unrecorded-dump"),
        pytest.param("checkout", {"marker": "{source}"}, 8, id="skips-marker-without-artifact-id"),
        pytest.param("checkout", {"marker": "{source}-1"}, 8, id="skips-marker-of-another-artifact"),
        pytest.param("checkout", {"expired": True}, 8, id="skips-expired-dump"),
    ],
)
def test_select_artifact_outputs_newest_compatible_master_dump(
    repository: Path,
    scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
    newest_source: str | None,
    newest_run: dict,
    limit: int,
) -> None:
    older = git(repository, "rev-parse", "HEAD")
    commit_schema_key(repository, {"posthog/migrations/0003_column.py": "column = True"})
    checkout = git(repository, "rev-parse", "HEAD")
    commit_schema_key(repository, {"posthog/migrations/0004_index.py": "index = True"})
    newer = git(repository, "rev-parse", "HEAD")
    git(repository, "checkout", "-q", checkout)
    source = {"newer": newer, "checkout": checkout, None: None}[newest_source]
    listing = write_listing(scratch / "listing", [mirror_run(source, **newest_run), mirror_run(older)])

    outputs = run_command(
        monkeypatch, scratch, repository, "select-artifact", "--listing", str(listing), "--limit", str(limit)
    )

    assert outputs == {"run_id": "101", "artifact_id": "9001"}


@pytest.mark.parametrize(
    "lock,listing_files",
    [
        pytest.param("version = 2", True, id="no-compatible-dump"),
        pytest.param("version = 1", False, id="listing-incomplete"),
    ],
)
def test_select_artifact_outputs_nothing_when_no_dump_is_usable(
    repository: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch, lock: str, listing_files: bool
) -> None:
    older = git(repository, "rev-parse", "HEAD")
    commit_schema_key(repository, {"uv.lock": lock})
    listing = write_listing(scratch / "listing", [mirror_run(older)])
    if not listing_files:
        (listing / "artifacts-100.json").unlink()

    assert run_command(monkeypatch, scratch, repository, "select-artifact", "--listing", str(listing)) == {}
