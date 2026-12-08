import io
import re
import sys
import gzip
import json
import hashlib
import zipfile
import argparse
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

WORKFLOW_PATH = ".depot/workflows/ci-backend.yml"
DB_ROUTING_PATHS = frozenset(
    {"products/db_routing.yaml", "posthog/product_db_config.py", "posthog/product_db_router.py"}
)
DJANGO_MIGRATION = re.compile(r"/migrations/[^/]+\.py$")
NON_DJANGO_MIGRATION = re.compile(r"/(clickhouse|async_migrations)/migrations/")
POSTGRES_IMAGE = re.compile(r"[ \t\n\v\f\r]*image:[ \t\n\v\f\r]*postgres:")
WHITESPACE = re.compile(r"[ \t\n\v\f\r]")
MASTER_SNAPSHOT_KEY = re.compile(r"posthog-schema-master-([0-9a-f]{40})")
MIRROR_WORKFLOW = ".github/workflows/ci-backend-schema-mirror.yml"
MIRRORED_DUMP_ARTIFACT = "migrated-schema"
MIRRORED_MARKER = re.compile(r"migrated-schema-mirrored-([0-9a-f]{40})")
SCHEMA_INPUT_PATHSPECS = ("*/migrations/*.py", "uv.lock", "docker-compose.base.yml", *sorted(DB_ROUTING_PATHS))


class GitError(Exception):
    pass


class GitRepository:
    def __init__(self, path: Path) -> None:
        self.path = path

    def run(self, *args: str) -> str:
        try:
            return subprocess.run(
                ["git", *args], cwd=self.path, check=True, capture_output=True, text=True, timeout=60
            ).stdout
        except subprocess.CalledProcessError as error:
            raise GitError(f"git {args[0]} failed: {error.stderr.strip()}") from error

    def has_commit(self, revision: str) -> bool:
        probe = ["git", "cat-file", "-e", f"{revision}^{{commit}}"]
        return subprocess.run(probe, cwd=self.path, capture_output=True, timeout=60).returncode == 0

    def files(self, revision: str) -> dict[str, str]:
        files: dict[str, str] = {}
        for entry in self.run("ls-tree", "-r", "-z", "--format=%(objectname) %(path)", revision).split("\0"):
            if entry:
                blob, path = entry.split(" ", 1)
                files[path] = blob
        return files


class GitHubApi:
    def __init__(self, repository: str) -> None:
        self.repository = repository

    def get(self, path: str) -> dict:
        return json.loads(self.download(path))

    def download(self, path: str) -> bytes:
        return subprocess.run(
            ["gh", "api", f"repos/{self.repository}/{path}"], check=True, capture_output=True, timeout=120
        ).stdout


def _is_master_branch_artifact(artifact: dict) -> bool:
    run = artifact["workflow_run"]
    return run["head_branch"] == "master" and run["head_repository_id"] == run["repository_id"]


def _is_master_mirror_run(run: dict) -> bool:
    # An artifact name does not identify the workflow that uploaded it, so this checks the run. A
    # schedule or dispatch run of the mirror on master runs master's copy of the workflow, and that
    # copy mirrors only dumps of commits on master.
    return (
        run["path"].split("@")[0] == MIRROR_WORKFLOW
        and run["event"] in ("schedule", "workflow_dispatch")
        and run["head_branch"] == "master"
        and run["head_repository"]["id"] == run["repository"]["id"]
    )


@dataclass(frozen=True, kw_only=True, slots=True)
class SchemaInputs:
    migrations: Mapping[str, str]
    uv_lock: str | None
    postgres_image: str
    db_routing: str

    @classmethod
    def read(cls, repository: GitRepository, revision: str) -> "SchemaInputs":
        files = repository.files(revision)
        compose = (
            repository.run("cat-file", "blob", files["docker-compose.base.yml"])
            if "docker-compose.base.yml" in files
            else ""
        )
        postgres_image = next((line for line in compose.split("\n") if POSTGRES_IMAGE.match(line)), "")
        return cls(
            migrations={
                path: blob
                for path, blob in files.items()
                if DJANGO_MIGRATION.search(path) and not NON_DJANGO_MIGRATION.search(path)
            },
            uv_lock=files.get("uv.lock"),
            postgres_image=WHITESPACE.sub("", postgres_image),
            db_routing="\n".join(f"{blob} {path}" for path, blob in files.items() if path in DB_ROUTING_PATHS),
        )

    def cache_key(self, epoch: str) -> str | None:
        # Other workflows compute this key in shell to restore the same dumps, so a change to
        # these bytes makes their exact restores miss.
        locked_files = [f"{blob} {path}" for path, blob in self.migrations.items()]
        if self.uv_lock is not None:
            locked_files.append(f"{self.uv_lock} uv.lock")
        if not locked_files:
            return None
        fingerprint = "\n".join(["\n".join(sorted(locked_files)), self.postgres_image, self.db_routing])
        return f"posthog-schema-mig-{epoch}-{hashlib.sha256(fingerprint.encode()).hexdigest()[:40]}"

    def incompatibility_with(self, checkout: "SchemaInputs") -> str | None:
        if self.postgres_image != checkout.postgres_image:
            return "Postgres image changed"
        if self.uv_lock != checkout.uv_lock:
            return "uv.lock changed"
        if self.db_routing != checkout.db_routing:
            return "database routing changed"
        # Reverts and squash retirement can change the meaning of recorded migrations.
        # New migrations are safe only when every cached migration still exists unchanged.
        for path, blob in self.migrations.items():
            if checkout.migrations.get(path) != blob:
                return f"cached migration changed or was removed: {path}"
        return None


class MasterSchemaCache:
    def __init__(self, checkout: Path) -> None:
        self.repository = GitRepository(checkout)

    def key(self, *, epoch: str) -> str | None:
        return SchemaInputs.read(self.repository, "HEAD").cache_key(epoch)

    def ancestor_keys(self, *, revision: str, epoch: str, limit: int) -> list[str]:
        checkout = SchemaInputs.read(self.repository, revision)
        seen = {checkout.cache_key(epoch)}
        keys: list[str] = []
        changes = self.repository.run(
            "log", "--first-parent", f"--max-count={limit * 4}", "--format=%H", revision, "--", *SCHEMA_INPUT_PATHSPECS
        )
        for commit in changes.split():
            parent = f"{commit}^1"
            if len(keys) == limit or not self.repository.has_commit(parent):
                break
            ancestor = SchemaInputs.read(self.repository, parent)
            key = ancestor.cache_key(epoch)
            if key is None or ancestor.incompatibility_with(checkout) is not None:
                break
            if key not in seen:
                seen.add(key)
                keys.append(key)
        return keys

    def validate(self, *, key: str, epoch: str, dump: Path) -> bool:
        try:
            reason = self._incompatibility_reason(key, epoch)
        # Discarding is always safe and a crash fails the job, so any error that stops
        # the proof of compatibility discards the dump.
        except Exception as error:
            reason = f"cannot read cached schema inputs: {type(error).__name__}: {error}"
        if reason is not None:
            # The restore step treats an existing dump as a cache hit.
            dump.unlink(missing_ok=True)
            sys.stdout.write(f"::notice::Discarded cached schema: {reason}; migrate will run from scratch\n")
            return False
        sys.stdout.write("Cached master schema is compatible; migrate will apply the missing migrations\n")
        return True

    def fetch_master_artifact(self, *, github: GitHubApi, epoch: str, dump: Path, limit: int) -> bool:
        # This restores only dumps that master's run of the mirror workflow published, so the
        # schema always comes from a migrate of a master commit.
        try:
            for artifact_id, source in self._mirrored_master_dumps(github, limit):
                if self._incompatibility_reason(f"posthog-schema-master-{source}", epoch) is not None:
                    continue
                with zipfile.ZipFile(io.BytesIO(github.download(f"actions/artifacts/{artifact_id}/zip"))) as archive:
                    content = archive.read("schema.sql.gz")
                gzip.decompress(content)
                # The prime step restores any dump it finds, so a step timeout during the write
                # must not leave a truncated file at the dump path.
                partial = dump.with_name(f"{dump.name}.partial")
                partial.write_bytes(content)
                partial.replace(dump)
                sys.stdout.write(f"Restored the master schema of {source}; migrate will apply the missing migrations\n")
                return True
        # Any error falls back to the full migrate, which is always correct.
        except Exception as error:
            dump.unlink(missing_ok=True)
            sys.stdout.write(
                f"::notice::Master schema artifact lookup failed ({type(error).__name__}: {error}); migrate will run from scratch\n"
            )
            return False
        sys.stdout.write(
            "::notice::No mirrored master schema is compatible with this checkout; migrate will run from scratch\n"
        )
        return False

    def _mirrored_master_dumps(self, github: GitHubApi, limit: int) -> Iterator[tuple[int, str]]:
        artifacts = github.get(f"actions/artifacts?name={MIRRORED_DUMP_ARTIFACT}&per_page=100")["artifacts"]
        # The listing says which branch and repository each artifact came from, so artifacts of
        # other branches and forks do not use up the limit or the API calls of the checks below.
        newest_first = sorted(
            (artifact for artifact in artifacts if not artifact["expired"] and _is_master_branch_artifact(artifact)),
            key=lambda artifact: artifact["created_at"],
            reverse=True,
        )
        master = github.get("git/ref/heads/master")["object"]["sha"]
        for artifact in newest_first[:limit]:
            run = github.get(f"actions/runs/{artifact['workflow_run']['id']}")
            if not _is_master_mirror_run(run):
                continue
            # head_branch holds the tag name for a run on a tag, so the run's commit must also be on
            # the master branch.
            comparison = github.get(f"compare/{run['head_sha']}...{master}?per_page=1")
            if comparison["status"] not in ("identical", "ahead"):
                continue
            # The mirror names its marker after the master commit the dump came from, and uploads it
            # only once the dump reached every destination.
            run_artifacts = github.get(f"actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
            sources = {match.group(1) for item in run_artifacts if (match := MIRRORED_MARKER.fullmatch(item["name"]))}
            if len(sources) == 1:
                yield artifact["id"], sources.pop()

    def _incompatibility_reason(self, key: str, epoch: str) -> str | None:
        match = MASTER_SNAPSHOT_KEY.fullmatch(key)
        if match is None:
            return "cache key is not a master snapshot"
        source = match.group(1)
        if not self.repository.has_commit(source):
            # A --filter fetch would turn the checkout into a partial clone for every later step.
            # A depth-1 fetch only transfers the objects that HEAD's tree lacks.
            self.repository.run("fetch", "--no-tags", "--depth=1", "origin", source)
        if self._epoch(source) != epoch:
            return "cache epoch changed"
        return SchemaInputs.read(self.repository, source).incompatibility_with(
            SchemaInputs.read(self.repository, "HEAD")
        )

    def _epoch(self, revision: str) -> str | None:
        # Backend CI runs the ancestor-keys command with the runner's system Python, which may lack PyYAML.
        import yaml

        workflow = yaml.safe_load(self.repository.run("show", f"{revision}:{WORKFLOW_PATH}"))
        epoch = workflow.get("env", {}).get("SCHEMA_CACHE_EPOCH")
        return None if epoch is None else str(epoch)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute and validate master schema dump cache keys")
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--epoch", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("key", help="Print the migration-set cache key of HEAD, or an empty line")
    validate = commands.add_parser("validate", help="Discard a master snapshot that HEAD cannot migrate forward")
    validate.add_argument("--dump", type=Path, required=True)
    validate.add_argument("--cache-key", required=True)
    ancestors = commands.add_parser(
        "ancestor-keys", help="Print the keys of older migration sets the revision can migrate forward from"
    )
    ancestors.add_argument("--revision", required=True)
    ancestors.add_argument("--limit", type=int, required=True)
    fetch = commands.add_parser(
        "fetch-artifact", help="Download the newest mirrored master dump that HEAD can migrate forward from"
    )
    fetch.add_argument("--dump", type=Path, required=True)
    fetch.add_argument("--github-repository", required=True)
    fetch.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()

    cache = MasterSchemaCache(args.repository)
    if args.command == "key":
        sys.stdout.write(f"{cache.key(epoch=args.epoch) or ''}\n")
    elif args.command == "ancestor-keys":
        for key in cache.ancestor_keys(revision=args.revision, epoch=args.epoch, limit=args.limit):
            sys.stdout.write(f"{key}\n")
    elif args.command == "fetch-artifact":
        cache.fetch_master_artifact(
            github=GitHubApi(args.github_repository), epoch=args.epoch, dump=args.dump, limit=args.limit
        )
    else:
        cache.validate(key=args.cache_key, epoch=args.epoch, dump=args.dump)


if __name__ == "__main__":
    main()
