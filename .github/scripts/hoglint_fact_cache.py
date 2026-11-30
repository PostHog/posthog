# ruff: noqa: T201 allow print statements
"""Carry Hoglint's fact database from a master push run to pull request runs of Backend CI.

Hoglint keeps per-file facts in one SQLite database per engine build,
`<cache root>/facts/<facts id>-l<layout>.sqlite`. A row is keyed by the extract config id and the
file's git blob oid, so a database from an older master tree still answers for every unchanged
file, and a changed file misses and is extracted again. Hoglint's design record
(docs/design/06-fact-cache-and-summaries.md in PostHog/hoglint) names `facts/` as the only store
that may be copied to another machine: the other stores are checked only against the reads their
writer declared, and `extractors/` and `engines/` hold binaries that a lookup runs.

`stage` runs on master pushes. It copies each database into a staging directory with SQLite's
backup API, which gives a consistent copy that includes the pages still in the write-ahead log.
The Actions cache then saves the staging directory.

`install` runs on pull requests. The Actions cache restores into a staging directory and never
into Hoglint's root, so a restore that stops halfway cannot reach a run. Each staged database is
copied to a temporary name in the root, must pass `PRAGMA quick_check` there, and is then renamed
onto its database name, so a copy that stops halfway leaves no live database. A database that fails
is dropped, and the run extracts its facts again. A checksum finds damage, not a forged entry, so trust comes from
the writer: only master pushes save this cache, and the merge queue never restores it.
"""

from __future__ import annotations

import os
import re
import sys
import shutil
import sqlite3
import argparse
import tempfile
from contextlib import closing
from pathlib import Path

# The name hoglint/native/factdb.py gives a database. Its `-wal`, `-shm`, `.opened` and `.pruned`
# files, and a database Hoglint moved aside as corrupt (`.corrupt-<time>`), do not match.
DATABASE_NAME = re.compile(r"[0-9a-f]+-l\d+\.sqlite")
# SQLite replays a stale `-wal` into a new main file of the same name, so a database with any of
# these files present is never replaced.
SIDECAR_SUFFIXES = ("-wal", "-shm")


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
                    f"::warning::The restored Hoglint fact database {staged.name} is damaged ({damage}), so Hoglint extracts every file again"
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
                print(f"{staged.name} is already in {self.facts}, so the restored copy is not used")
                continue
            target = self.install_one(staged)
            if target is not None:
                installed.append(target)
        return installed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["stage", "install"])
    parser.add_argument("staging", type=Path, help="the directory the Actions cache saves or restores")
    args = parser.parse_args(argv)
    cache = FactCache(hoglint_cache_root(), args.staging)

    if args.command == "stage":
        try:
            staged = cache.stage()
        except FactCacheError as error:
            print(f"::warning::{error}, so there is nothing to save")
            return 1
        for path in staged:
            print(f"Staged {path.name} ({size_in_mb(path)})")
        return 0

    installed = cache.install()
    if not installed:
        print("No restored Hoglint fact database was installed, so Hoglint starts cold")
    for path in installed:
        print(f"Installed {path.name} ({size_in_mb(path)}) into {cache.facts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
