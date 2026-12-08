import os
import re
import sys
import json
import hashlib
import argparse
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import count, islice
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
# The workflow is read as text, not YAML, because the commands run on a hosted runner's system
# Python, and the runner image does not guarantee PyYAML.
TOP_LEVEL_ENV = re.compile(r"^env:[ \t]*\n((?:(?:[ \t][^\n]*)?\n)*)", re.MULTILINE)
SCHEMA_CACHE_EPOCH = re.compile(r"^[ \t]+SCHEMA_CACHE_EPOCH:[ \t]*(['\"]?)([^'\" \t\n#]+)\1", re.MULTILINE)
MIRROR_WORKFLOW = ".github/workflows/ci-backend-schema-mirror.yml"
MIRRORED_DUMP_ARTIFACT = "migrated-schema"
# The mirror names a recorded dump by its source commit and by the ID of the artifact it uploaded.
MIRRORED_MARKER = re.compile(r"migrated-schema-mirrored-([0-9a-f]{40})-([0-9]+)")
ARTIFACT_PAGE_SIZE = 100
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
        # In a partial clone, reading a missing commit fetches it together with its whole history,
        # where the caller's depth-1 fetch transfers one commit.
        environment = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
        return subprocess.run(probe, cwd=self.path, env=environment, capture_output=True, timeout=60).returncode == 0

    def files(self, revision: str) -> dict[str, str]:
        files: dict[str, str] = {}
        for entry in self.run("ls-tree", "-r", "-z", "--format=%(objectname) %(path)", revision).split("\0"):
            if entry:
                blob, path = entry.split(" ", 1)
                files[path] = blob
        return files


class ApiBudgetExhausted(Exception):
    pass


# Every CI run that may need a fallback dump walks the mirror's artifacts with the shared
# GITHUB_TOKEN, so the walk has a fixed call budget.
class GitHubApi:
    def __init__(self, repository: str, *, budget: int) -> None:
        self.repository = repository
        self.remaining = budget

    def get(self, path: str) -> dict:
        if self.remaining <= 0:
            raise ApiBudgetExhausted
        self.remaining -= 1
        try:
            response = subprocess.run(
                ["gh", "api", f"repos/{self.repository}/{path}"], check=True, capture_output=True, text=True, timeout=60
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"gh api {path} failed: {error.stderr.strip()}") from error
        return json.loads(response.stdout)


def _is_master_mirror_run(run: dict) -> bool:
    # An artifact name does not identify the workflow that uploaded it, so this checks the run.
    # GitHub starts a scheduled run only on the default branch, so such a run used master's copy of
    # the workflow. A dispatch can target any ref, so its head_branch alone does not prove that.
    return (
        run["path"].split("@")[0] == MIRROR_WORKFLOW
        and run["event"] == "schedule"
        and run["conclusion"] == "success"
        and run["head_branch"] == "master"
        and run["head_repository"]["id"] == run["repository"]["id"]
    )


@dataclass(frozen=True, kw_only=True, slots=True)
class MirroredDump:
    run_id: int
    artifact_id: int
    source: str


def _published_dump(api: GitHubApi, run_id: int) -> MirroredDump | None:
    if not _is_master_mirror_run(api.get(f"actions/runs/{run_id}")):
        return None
    artifacts = api.get(f"actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
    dumps = {item["id"] for item in artifacts if item["name"] == MIRRORED_DUMP_ARTIFACT and not item["expired"]}
    markers = [match for item in artifacts if (match := MIRRORED_MARKER.fullmatch(item["name"]))]
    # The mirror uploads the marker only once the dump reached every destination. A rerun can
    # upload another dump next to an earlier marker, so the marker must name this exact dump.
    if len(markers) == 1 and int(markers[0].group(2)) in dumps:
        return MirroredDump(run_id=run_id, artifact_id=int(markers[0].group(2)), source=markers[0].group(1))
    return None


def _mirrored_master_dumps(api: GitHubApi) -> Iterator[MirroredDump]:
    # Listing the dumps rather than the mirror's runs keeps the ticks that had nothing to mirror
    # from crowding a retained dump out of the walk. The listing is newest first.
    checked: set[int] = set()
    for page in count(1):
        artifacts = api.get(
            f"actions/artifacts?name={MIRRORED_DUMP_ARTIFACT}&per_page={ARTIFACT_PAGE_SIZE}&page={page}"
        )["artifacts"]
        for artifact in artifacts:
            run = artifact["workflow_run"]
            if artifact["expired"] or run["id"] in checked or run["head_branch"] != "master":
                continue
            checked.add(run["id"])
            if (dump := _published_dump(api, run["id"])) is not None:
                yield dump
        if len(artifacts) < ARTIFACT_PAGE_SIZE:
            return


def is_mirrored(api: GitHubApi, source: str) -> bool:
    # Every publication also uploads a marker named by the source commit alone, so that name finds
    # the runs to check. Only a scheduled run's publication counts, because consumers read no other.
    markers = api.get(f"actions/artifacts?name=migrated-schema-mirrored-{source}&per_page=20")["artifacts"]
    for run_id in dict.fromkeys(item["workflow_run"]["id"] for item in markers if not item["expired"]):
        dump = _published_dump(api, run_id)
        if dump is not None and dump.source == source:
            return True
    return False


def _set_outputs(**outputs: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as output:
            output.writelines(f"{name}={value}\n" for name, value in outputs.items())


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
    def __init__(self, checkout: Path, *, revision: str = "HEAD") -> None:
        self.repository = GitRepository(checkout)
        self.revision = revision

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
            sys.stdout.write(f"::notice::Discarded cached schema: {reason}\n")
            return False
        sys.stdout.write("Cached master schema is compatible; migrate will apply the missing migrations\n")
        return True

    def select_master_artifact(self, *, api: GitHubApi, epoch: str, limit: int) -> MirroredDump | None:
        try:
            if not self.repository.has_commit(self.revision):
                self.repository.run("fetch", "--no-tags", "--depth=1", "origin", self.revision)
            for dump in islice(_mirrored_master_dumps(api), limit):
                if self._incompatibility_reason(f"posthog-schema-master-{dump.source}", epoch) is None:
                    sys.stdout.write(f"Selected the master schema of {dump.source}\n")
                    return dump
        except ApiBudgetExhausted:
            sys.stdout.write(
                "::notice::The API budget ran out before a compatible master schema was found; migrate will run from scratch\n"
            )
            return None
        # Any error falls back to the full migrate, which is always correct.
        except Exception as error:
            sys.stdout.write(
                f"::notice::Master schema artifact lookup failed ({type(error).__name__}: {error}); migrate will run from scratch\n"
            )
            return None
        sys.stdout.write(
            "::notice::No mirrored master schema is compatible with this checkout; migrate will run from scratch\n"
        )
        return None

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
            SchemaInputs.read(self.repository, self.revision)
        )

    def _epoch(self, revision: str) -> str | None:
        env = TOP_LEVEL_ENV.search(self.repository.run("show", f"{revision}:{WORKFLOW_PATH}"))
        epoch = SCHEMA_CACHE_EPOCH.search(env.group(1)) if env else None
        return epoch.group(2) if epoch else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute and validate master schema dump cache keys")
    parser.add_argument("--repository", type=Path, default=Path("."))
    parser.add_argument("--epoch")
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
    select = commands.add_parser(
        "select-artifact", help="Output the newest mirrored master dump that the revision can migrate forward from"
    )
    select.add_argument("--revision", required=True)
    select.add_argument("--limit", type=int, default=8, help="Mirrored dumps to check for compatibility")
    select.add_argument("--api-budget", type=int, default=30)
    mirrored = commands.add_parser(
        "mirrored", help="Print whether a scheduled mirror run already published the dump of a source commit"
    )
    mirrored.add_argument("--source", required=True)
    mirrored.add_argument("--api-budget", type=int, default=45)
    args = parser.parse_args()
    if args.command != "mirrored" and args.epoch is None:
        parser.error(f"{args.command} needs --epoch")

    if args.command == "mirrored":
        api = GitHubApi(os.environ["GITHUB_REPOSITORY"], budget=args.api_budget)
        sys.stdout.write(f"{str(is_mirrored(api, args.source)).lower()}\n")
        return
    cache = MasterSchemaCache(args.repository, revision=args.revision if args.command == "select-artifact" else "HEAD")
    if args.command == "key":
        sys.stdout.write(f"{cache.key(epoch=args.epoch) or ''}\n")
    elif args.command == "ancestor-keys":
        for key in cache.ancestor_keys(revision=args.revision, epoch=args.epoch, limit=args.limit):
            sys.stdout.write(f"{key}\n")
    elif args.command == "select-artifact":
        api = GitHubApi(os.environ["GITHUB_REPOSITORY"], budget=args.api_budget)
        dump = cache.select_master_artifact(api=api, epoch=args.epoch, limit=args.limit)
        if dump is not None:
            _set_outputs(run_id=str(dump.run_id), artifact_id=str(dump.artifact_id), source=dump.source)
    else:
        kept = cache.validate(key=args.cache_key, epoch=args.epoch, dump=args.dump)
        _set_outputs(kept=str(kept).lower())


if __name__ == "__main__":
    main()
