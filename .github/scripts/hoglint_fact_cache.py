# ruff: noqa: T201 allow print statements
"""Carry Hoglint's fact database from a master push run to pull request runs of Backend CI.

Hoglint keeps per-file facts in one SQLite database per engine build,
`<cache root>/facts/<facts id>-l<layout>.sqlite`. A row is keyed by the extract config id and the
file's git blob oid, so a database from an older master tree still answers for every unchanged
file, and a changed file misses and is extracted again. Hoglint's design record
(docs/design/06-fact-cache-and-summaries.md in PostHog/hoglint) names `facts/` as the only store
that may be copied to another machine: the other stores are checked only against the reads their
writer declared, and `extractors/` and `engines/` hold binaries that a lookup runs.

`stage` runs in the repo-boundaries job of a master push, after its Hoglint check passed. It copies
each database into a staging directory with SQLite's backup API, which gives a consistent copy that
includes the pages still in the write-ahead log. That run uploads the staging directory as a Depot
artifact. .github/workflows/ci-backend-hoglint-facts-mirror.yml, which runs only on master, copies
the newest such artifact into a GitHub artifact.

`install` runs on pull requests, with the zip of that GitHub artifact. The zip is untrusted input
until it passes the checks here, so it is never unpacked into the workspace or Hoglint's root. Every
member must be a regular file named `facts/<database name>` and the whole archive must stay under a
size cap, or nothing is used. The databases go into a staging directory first. Each one is copied
to a temporary name in the root, must pass `PRAGMA quick_check` there, and is then renamed onto its
database name, so a copy that stops halfway leaves no live database. A database that fails is
dropped, and the run extracts its facts again.

A checksum finds damage, not a forged database, so trust comes from the writer. Only the master
mirror workflow can write the GitHub artifact a pull request reads, and that workflow takes facts
only from the repo-boundaries job of a master push run. A pull request cannot write into either run.
The merge queue never installs this database.
"""

from __future__ import annotations

import os
import re
import sys
import json
import stat
import shutil
import sqlite3
import zipfile
import argparse
import tempfile
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

# The name hoglint/native/factdb.py gives a database. Its `-wal`, `-shm`, `.opened` and `.pruned`
# files, and a database Hoglint moved aside as corrupt (`.corrupt-<time>`), do not match.
DATABASE_NAME = re.compile(r"[0-9a-f]+-l\d+\.sqlite")
# SQLite replays a stale `-wal` into a new main file of the same name, so a database with any of
# these files present is never replaced.
SIDECAR_SUFFIXES = ("-wal", "-shm")
# The layout `stage` writes, relative to the uploaded staging directory.
ARCHIVE_MEMBER = re.compile(r"facts/([0-9a-f]+-l\d+\.sqlite)")
ARCHIVE_DIRECTORY = "facts/"
# A database for the whole repo is a few hundred MB. The cap keeps an archive from filling the disk.
MAX_UNPACKED_BYTES = 4 * 1024**3
ARTIFACT_NAME = "hoglint-facts"
MIRROR_WORKFLOW_PATH = ".github/workflows/ci-backend-hoglint-facts-mirror.yml"
# The mirror's triggers. Neither runs on a pull request branch.
MIRROR_EVENTS = frozenset({"schedule", "workflow_dispatch"})
GITHUB_TIMEOUT_SECONDS = 30
DOWNLOAD_TIMEOUT_SECONDS = 150


class FactCacheError(Exception):
    pass


def hoglint_cache_root() -> Path:
    """The cache root Hoglint resolves in hoglint/ledger/cache.py."""
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "hoglint"


def fact_databases(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.is_file() and DATABASE_NAME.fullmatch(path.name))


def size_in_mb(path: Path) -> str:
    return f"{path.stat().st_size / 1024**2:.0f} MB"


class ArtifactMirror:
    """Reads the GitHub artifact that the master mirror workflow publishes."""

    def __init__(self, repo: str) -> None:
        self.repo = repo

    @staticmethod
    def newest_artifact_id(runs: list[dict[str, Any]], artifacts: list[dict[str, Any]]) -> int | None:
        """Any workflow can upload an artifact of this name, so only one from a mirror run on master counts."""
        trusted_runs = {
            run["id"]
            for run in runs
            if run["path"] == MIRROR_WORKFLOW_PATH
            and run["head_branch"] == "master"
            and run["event"] in MIRROR_EVENTS
            and run["conclusion"] == "success"
            and run["head_repository"]["id"] == run["repository"]["id"]
        }
        for artifact in sorted(artifacts, key=lambda artifact: artifact["created_at"], reverse=True):
            if (
                artifact["name"] == ARTIFACT_NAME
                and not artifact["expired"]
                and artifact["workflow_run"]["id"] in trusted_runs
            ):
                return artifact["id"]
        return None

    def read(self, path: str) -> Any:
        result = subprocess.run(
            ["gh", "api", f"repos/{self.repo}/{path}"],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=GITHUB_TIMEOUT_SECONDS,
        )
        return json.loads(result.stdout)

    def download(self, archive: Path) -> int | None:
        workflow = Path(MIRROR_WORKFLOW_PATH).name
        runs = self.read(f"actions/workflows/{workflow}/runs?branch=master&status=success&per_page=50")
        artifacts = self.read(f"actions/artifacts?name={ARTIFACT_NAME}&per_page=50")
        artifact_id = self.newest_artifact_id(runs["workflow_runs"], artifacts["artifacts"])
        if artifact_id is None:
            return None
        archive.parent.mkdir(parents=True, exist_ok=True)
        with archive.open("wb") as target:
            subprocess.run(
                ["gh", "api", f"repos/{self.repo}/actions/artifacts/{artifact_id}/zip"],
                check=True,
                stdout=target,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
            )
        return artifact_id


class FactCache:
    def __init__(self, cache_root: Path, staging: Path) -> None:
        self.facts = cache_root / "facts"
        self.staged_facts = staging / "facts"

    @staticmethod
    def back_up(source: Path, target: Path) -> None:
        with closing(sqlite3.connect(source)) as reader, closing(sqlite3.connect(target)) as writer:
            reader.backup(writer)
            # One self-contained file. Hoglint sets WAL mode again each time it opens a database.
            writer.execute("PRAGMA journal_mode = DELETE")

    @staticmethod
    def damage(database: Path) -> str | None:
        """What `PRAGMA quick_check` reports for `database`, or None when it reports nothing."""
        try:
            with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
                rows = connection.execute("PRAGMA quick_check").fetchall()
        except sqlite3.DatabaseError as error:
            return str(error)
        if rows == [("ok",)]:
            return None
        return "; ".join(str(row[0]) for row in rows[:5])

    def is_taken(self, name: str) -> bool:
        target = self.facts / name
        return target.exists() or any(Path(f"{target}{suffix}").exists() for suffix in SIDECAR_SUFFIXES)

    def stage(self) -> list[Path]:
        databases = fact_databases(self.facts)
        if not databases:
            raise FactCacheError(f"no fact database under {self.facts}")
        shutil.rmtree(self.staged_facts, ignore_errors=True)
        self.staged_facts.mkdir(parents=True)
        staged = []
        for database in databases:
            target = self.staged_facts / database.name
            self.back_up(database, target)
            staged.append(target)
        return staged

    @staticmethod
    def database_name(member: zipfile.ZipInfo) -> str:
        match = ARCHIVE_MEMBER.fullmatch(member.filename)
        if match is None:
            raise FactCacheError(f"the archive holds {member.filename!r}, which is not a fact database")
        # Zips from tools that record no file mode carry 0 here.
        if stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
            raise FactCacheError(f"the archive member {member.filename} is not a regular file")
        return match.group(1)

    def unpack(self, archive: Path, max_bytes: int = MAX_UNPACKED_BYTES) -> list[Path]:
        """Every member is checked before any is written, so a rejected archive stages nothing."""
        shutil.rmtree(self.staged_facts, ignore_errors=True)
        try:
            with zipfile.ZipFile(archive) as bundle:
                members = [member for member in bundle.infolist() if member.filename != ARCHIVE_DIRECTORY]
                names = [self.database_name(member) for member in members]
                if len(set(names)) != len(names):
                    raise FactCacheError("the archive holds a database name twice")
                if sum(member.file_size for member in members) > max_bytes:
                    raise FactCacheError(f"the archive unpacks to more than {max_bytes} bytes")
                self.staged_facts.mkdir(parents=True)
                for member, name in zip(members, names):
                    # zipfile reads no more than the member's declared size and then checks its CRC,
                    # so a member cannot write past the cap checked above.
                    with bundle.open(member) as source, (self.staged_facts / name).open("xb") as target:
                        shutil.copyfileobj(source, target)
        except Exception:
            shutil.rmtree(self.staged_facts, ignore_errors=True)
            raise
        return fact_databases(self.staged_facts)

    def install_one(self, staged: Path) -> Path | None:
        # The staging directory can be on another filesystem than the root, so the copy is not
        # atomic. It goes to a temporary name next to the target, which Hoglint never opens, and
        # only a copy that passes quick_check is renamed onto the database name.
        self.facts.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=self.facts, prefix=f".{staged.name}.", suffix=".partial")
        os.close(descriptor)
        partial = Path(name)
        try:
            shutil.copyfile(staged, partial)
            damage = self.damage(partial)
            if damage is not None:
                print(
                    f"::warning::The downloaded Hoglint fact database {staged.name} is damaged ({damage}), so Hoglint extracts every file again"
                )
                return None
            target = self.facts / staged.name
            os.replace(partial, target)
            return target
        except OSError as error:
            print(f"::warning::Could not install {staged.name} ({error}), so Hoglint extracts every file again")
            return None
        finally:
            partial.unlink(missing_ok=True)

    def install(self) -> list[Path]:
        installed = []
        for staged in fact_databases(self.staged_facts):
            if self.is_taken(staged.name):
                print(f"{staged.name} is already in {self.facts}, so the downloaded copy is not used")
                continue
            target = self.install_one(staged)
            if target is not None:
                installed.append(target)
        return installed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    stage_parser = commands.add_parser("stage")
    stage_parser.add_argument("staging", type=Path, help="the directory the master run uploads")
    download_parser = commands.add_parser("download")
    download_parser.add_argument("archive", type=Path, help="where the zip goes, outside the workspace")
    install_parser = commands.add_parser("install")
    install_parser.add_argument("archive", type=Path, help="the zip of the mirrored GitHub artifact")
    install_parser.add_argument("staging", type=Path, help="an empty directory outside the workspace")
    args = parser.parse_args(argv)

    if args.command == "download":
        artifact_id = ArtifactMirror(os.environ["GITHUB_REPOSITORY"]).download(args.archive)
        if artifact_id is None:
            print(f"::warning::No mirrored {ARTIFACT_NAME} artifact from master, so Hoglint starts cold")
            return 1
        print(f"Downloaded artifact {artifact_id} ({size_in_mb(args.archive)})")
        return 0

    cache = FactCache(hoglint_cache_root(), args.staging)

    if args.command == "stage":
        try:
            staged = cache.stage()
        except FactCacheError as error:
            print(f"::warning::{error}, so there is nothing to upload")
            return 1
        for path in staged:
            print(f"Staged {path.name} ({size_in_mb(path)})")
        return 0

    try:
        cache.unpack(args.archive)
    except (FactCacheError, zipfile.BadZipFile) as error:
        print(f"::warning::The Hoglint fact archive is not used ({error}), so Hoglint starts cold")
        return 1
    installed = cache.install()
    if not installed:
        print("No downloaded Hoglint fact database was installed, so Hoglint starts cold")
    for path in installed:
        print(f"Installed {path.name} ({size_in_mb(path)}) into {cache.facts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
