import io
import sys
import gzip
import zipfile
import subprocess
from pathlib import Path

import pytest

from master_schema_cache import GitHubApi, MasterSchemaCache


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


MASTER_HEAD = "f" * 40
MASTER_MIRROR_RUN = {
    "path": ".github/workflows/ci-backend-schema-mirror.yml",
    "head_sha": "a" * 40,
    "event": "schedule",
    "head_branch": "master",
    "head_repository": {"id": 1},
    "repository": {"id": 1},
}


def mirrored(source: str, schema: bytes, *, recorded: bool = True, **run: object) -> tuple[str, bytes, bool, dict]:
    return source, schema, recorded, {**MASTER_MIRROR_RUN, **run}


class FakeGitHubApi(GitHubApi):
    def __init__(self, dumps: list[tuple[str, bytes, bool, dict]]) -> None:
        super().__init__("PostHog/posthog")
        artifacts: list[dict] = []
        self.responses: dict[str, dict] = {
            "actions/artifacts?name=migrated-schema&per_page=100": {"artifacts": artifacts},
            "git/ref/heads/master": {"object": {"sha": MASTER_HEAD}},
        }
        self.archives: dict[str, bytes] = {}
        for number, (source, schema, recorded, run) in enumerate(dumps):
            run_id = 100 + number
            artifacts.append(
                {
                    "id": number,
                    "expired": False,
                    "created_at": f"2026-12-08T09:{59 - number:02d}:00Z",
                    "workflow_run": {
                        "id": run_id,
                        "head_branch": run["head_branch"],
                        "head_repository_id": run["head_repository"]["id"],
                        "repository_id": run["repository"]["id"],
                    },
                }
            )
            self.responses[f"actions/runs/{run_id}"] = {"id": run_id, **run}
            on_master = run["head_sha"] == MASTER_MIRROR_RUN["head_sha"]
            self.responses[f"compare/{run['head_sha']}...{MASTER_HEAD}?per_page=1"] = {
                "status": "ahead" if on_master else "diverged"
            }
            run_artifacts = [{"name": "migrated-schema"}]
            if recorded:
                run_artifacts.append({"name": f"migrated-schema-mirrored-{source}"})
            self.responses[f"actions/runs/{run_id}/artifacts?per_page=100"] = {"artifacts": run_artifacts}
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("schema.sql.gz", schema)
            self.archives[f"actions/artifacts/{number}/zip"] = archive.getvalue()

    def get(self, path: str) -> dict:
        return self.responses[path]

    def download(self, path: str) -> bytes:
        return self.archives[path]


@pytest.mark.parametrize(
    "newest_source,newest_run",
    [
        pytest.param("newer", {}, id="skips-dump-newer-than-checkout"),
        pytest.param("checkout", {"event": "pull_request"}, id="skips-pull-request-run"),
        pytest.param("checkout", {"head_repository": {"id": 2}}, id="skips-fork-run"),
        pytest.param(
            "checkout", {"event": "workflow_dispatch", "head_branch": "feature"}, id="skips-dispatch-on-other-branch"
        ),
        pytest.param(
            "checkout", {"event": "workflow_dispatch", "head_sha": "b" * 40}, id="skips-master-tag-off-master-branch"
        ),
        pytest.param("checkout", {"path": ".github/workflows/ci-backend.yml"}, id="skips-other-workflow"),
        pytest.param("checkout", {"recorded": False}, id="skips-unrecorded-dump"),
    ],
)
def test_fetch_artifact_restores_newest_compatible_master_dump(
    repository: Path, newest_source: str, newest_run: dict
) -> None:
    older = git(repository, "rev-parse", "HEAD")
    commit_schema_key(repository, {"posthog/migrations/0003_column.py": "column = True"})
    checkout = git(repository, "rev-parse", "HEAD")
    commit_schema_key(repository, {"posthog/migrations/0004_index.py": "index = True"})
    newer = git(repository, "rev-parse", "HEAD")
    git(repository, "checkout", "-q", checkout)
    source = newer if newest_source == "newer" else checkout
    github = FakeGitHubApi(
        [
            mirrored(source, gzip.compress(b"newest dump"), **newest_run),
            mirrored(older, gzip.compress(b"older master dump")),
        ]
    )
    dump = repository / "schema.sql.gz"

    assert MasterSchemaCache(repository).fetch_master_artifact(github=github, epoch="v2", dump=dump, limit=8) is True
    assert gzip.decompress(dump.read_bytes()) == b"older master dump"


@pytest.mark.parametrize(
    "lock,schema",
    [
        pytest.param("version = 2", gzip.compress(b"older master dump"), id="no-compatible-dump"),
        pytest.param("version = 1", b"truncated dump", id="corrupt-dump"),
    ],
)
def test_fetch_artifact_leaves_no_dump_when_none_is_usable(repository: Path, lock: str, schema: bytes) -> None:
    older = git(repository, "rev-parse", "HEAD")
    commit_schema_key(repository, {"uv.lock": lock})
    dump = repository / "schema.sql.gz"

    github = FakeGitHubApi([mirrored(older, schema)])

    assert MasterSchemaCache(repository).fetch_master_artifact(github=github, epoch="v2", dump=dump, limit=8) is False
    assert not dump.exists()
