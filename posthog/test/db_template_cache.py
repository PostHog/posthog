"""Opt-in cache of set-up test databases, kept as Postgres template databases.

With POSTHOG_TEST_DB_TEMPLATE_CACHE=1, a pytest session that finds no usable test database clones one
from a template with `CREATE DATABASE ... TEMPLATE`, instead of running every migration. A template is a
snapshot of the test databases taken right after setup and before any test runs. Its label, stored as the
comment of the template database, holds a fingerprint of everything that shapes the schema and seed data.
Only an exact fingerprint match is cloned as-is. An older template is used as a starting point only when
the checkout holds every one of its migrations unchanged, so `migrate` can bring it forward.
"""

from __future__ import annotations

import os
import json
import time
import hashlib
import dataclasses
import importlib.util
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from types import TracebackType
from typing import Any

from unittest import mock

import django
from django.apps import apps
from django.conf import settings
from django.core import management
from django.core.management.base import BaseCommand
from django.db import connections
from django.db.backends.base.creation import TEST_DATABASE_PREFIX
from django.db.migrations.loader import MigrationLoader
from django.test.utils import get_unique_databases_and_mirrors

import psycopg
from psycopg import sql

from posthog.dataclasses import frozen
from posthog.product_db_config import PRODUCT_DB_ROUTING_FILE

ENABLE_ENV_VAR = "POSTHOG_TEST_DB_TEMPLATE_CACHE"
TEMPLATE_PREFIX = "posthog_test_tmpl_"
TEMPLATES_TO_KEEP = 3
LABEL_VERSION = 1
# The first key of every advisory lock this module takes, so that its locks cannot collide with other users
# of two-key advisory locks on the same server.
LOCK_NAMESPACE = 0x54_44_42_54
# Sized past a full build of the test databases, which is the longest time a session holds a lock.
LOCK_TIMEOUT = "60min"
NAME_FINGERPRINT_LENGTH = 16
DEFAULT_ROLE = "default"
PERSONS_ROLE = "persons"
PERSONS_MIGRATIONS_PATH = Path("rust/persons_migrations")
PRODUCT_WRITER_ALIAS_SUFFIX = "_db_writer"
SCHEMA_SOURCE_PATHS = (
    Path(PRODUCT_DB_ROUTING_FILE),
    Path("posthog/product_db_config.py"),
    Path("posthog/product_db_router.py"),
    Path("posthog/management/commands/ensure_migration_defaults.py"),
)
# max_migration.txt only names the newest migration, so it changes with every new migration without
# changing what the existing migrations build.
IGNORED_MIGRATION_DIR_FILES = frozenset({"max_migration.txt"})


def is_enabled() -> bool:
    return os.environ.get(ENABLE_ENV_VAR, "0").lower() in {"1", "true", "yes"}


def _digest(parts: Iterable[str]) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(part.encode())
        hasher.update(b"\0")
    return hasher.hexdigest()


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@frozen
class MigrationFile:
    name: str
    digest: str


@frozen
class MigrationSet:
    """The migrations of one Django app or of the persons sqlx directory, sorted by name."""

    migrations: tuple[MigrationFile, ...]
    support_digest: str

    @classmethod
    def read_django(cls, directory: Path) -> MigrationSet:
        # Matches what Django's MigrationLoader imports as a migration: top-level modules whose names do not
        # start with "_" or "~". The other files, such as helpers the migrations import, count as support.
        migrations: list[MigrationFile] = []
        support: list[str] = []
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.name in IGNORED_MIGRATION_DIR_FILES:
                continue
            relative = path.relative_to(directory).as_posix()
            if path.parent == directory and path.suffix == ".py" and not path.name.startswith(("_", "~")):
                migrations.append(MigrationFile(name=path.stem, digest=_file_digest(path)))
            else:
                support.append(f"{relative} {_file_digest(path)}")
        return cls(migrations=tuple(migrations), support_digest=_digest(support))

    @classmethod
    def read_sqlx(cls, directory: Path) -> MigrationSet:
        migrations = tuple(
            MigrationFile(name=path.name, digest=_file_digest(path))
            for path in sorted(directory.iterdir())
            if path.is_file()
        )
        return cls(migrations=migrations, support_digest=_digest([]))

    def prefix_digest(self, count: int) -> str:
        return _digest(f"{migration.name} {migration.digest}" for migration in self.migrations[:count])

    def summary(self) -> MigrationSetSummary:
        return MigrationSetSummary(
            count=len(self.migrations),
            digest=self.prefix_digest(len(self.migrations)),
            support_digest=self.support_digest,
        )

    def extends(self, summary: MigrationSetSummary) -> bool:
        # New migrations sort after the existing ones, so a set that only gained migrations keeps the old
        # set as its prefix. A migration that sorts earlier fails the check, which only costs a rebuild.
        return (
            self.support_digest == summary.support_digest
            and len(self.migrations) >= summary.count
            and self.prefix_digest(summary.count) == summary.digest
        )


@frozen
class MigrationSetSummary:
    count: int
    digest: str
    support_digest: str


@frozen
class SchemaInputs:
    """Everything that decides what a test database holds after setup.

    `base_digest` covers the inputs that must match exactly. The migration sets may grow, because `migrate`
    and sqlx apply new migrations to an older database.
    """

    base_digest: str
    migration_sets: Mapping[str, MigrationSet]

    @property
    def fingerprint(self) -> str:
        summaries = self.summaries()
        return _digest(
            [
                self.base_digest,
                *(
                    f"{name} {summary.count} {summary.digest} {summary.support_digest}"
                    for name, summary in sorted(summaries.items())
                ),
            ]
        )

    def summaries(self) -> dict[str, MigrationSetSummary]:
        return {name: migration_set.summary() for name, migration_set in self.migration_sets.items()}

    def extends(self, label: TemplateLabel) -> bool:
        if label.base_digest != self.base_digest:
            return False
        for name, summary in label.migration_sets.items():
            current = self.migration_sets.get(name)
            if current is None or not current.extends(summary):
                return False
        return True


def read_schema_inputs(repo_root: Path, setup_sources: Sequence[str]) -> SchemaInputs:
    """Read the schema inputs of the checkout from disk, without importing a migration module."""
    migration_sets: dict[str, MigrationSet] = {}
    for app_config in apps.get_app_configs():
        module_name, _explicit = MigrationLoader.migrations_module(app_config.label)
        if module_name is None:
            continue
        try:
            spec = importlib.util.find_spec(module_name)
        except ModuleNotFoundError:
            continue
        if spec is None or not spec.submodule_search_locations:
            continue
        migration_sets[f"django:{app_config.label}"] = MigrationSet.read_django(
            Path(next(iter(spec.submodule_search_locations)))
        )
    migration_sets["sqlx:persons"] = MigrationSet.read_sqlx(repo_root / PERSONS_MIGRATIONS_PATH)

    base_digest = _digest(
        [
            f"label version {LABEL_VERSION}",
            f"django {django.get_version()}",
            *(f"{path} {_file_digest(repo_root / path)}" for path in SCHEMA_SOURCE_PATHS),
            *setup_sources,
        ]
    )
    return SchemaInputs(base_digest=base_digest, migration_sets=migration_sets)


@frozen
class TemplateLabel:
    fingerprint: str
    base_digest: str
    migration_sets: Mapping[str, MigrationSetSummary]
    roles: tuple[str, ...]
    migration_rows: int
    built_at: float
    used_at: float

    @classmethod
    def for_inputs(cls, inputs: SchemaInputs, *, roles: Iterable[str], migration_rows: int) -> TemplateLabel:
        return cls(
            fingerprint=inputs.fingerprint,
            base_digest=inputs.base_digest,
            migration_sets=inputs.summaries(),
            roles=tuple(sorted(roles)),
            migration_rows=migration_rows,
            built_at=time.time(),
            used_at=time.time(),
        )

    @classmethod
    def from_comment(cls, comment: str | None) -> TemplateLabel | None:
        if not comment:
            return None
        try:
            data = json.loads(comment)
            if data.get("version") != LABEL_VERSION:
                return None
            return cls(
                fingerprint=str(data["fingerprint"]),
                base_digest=str(data["base_digest"]),
                migration_sets={
                    name: MigrationSetSummary(count=int(count), digest=str(digest), support_digest=str(support))
                    for name, (count, digest, support) in data["migration_sets"].items()
                },
                roles=tuple(str(role) for role in data["roles"]),
                migration_rows=int(data["migration_rows"]),
                built_at=float(data["built_at"]),
                used_at=float(data["used_at"]),
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    def to_comment(self) -> str:
        return json.dumps(
            {
                "version": LABEL_VERSION,
                "fingerprint": self.fingerprint,
                "base_digest": self.base_digest,
                "migration_sets": {
                    name: [summary.count, summary.digest, summary.support_digest]
                    for name, summary in sorted(self.migration_sets.items())
                },
                "roles": list(self.roles),
                "migration_rows": self.migration_rows,
                "built_at": self.built_at,
                "used_at": self.used_at,
            },
            separators=(",", ":"),
        )

    def touched(self) -> TemplateLabel:
        return dataclasses.replace(self, used_at=time.time())


def template_names(fingerprint: str, roles: Iterable[str]) -> dict[str, str]:
    main = f"{TEMPLATE_PREFIX}{fingerprint[:NAME_FINGERPRINT_LENGTH]}"
    names = {role: main if role == DEFAULT_ROLE else f"{main}_{role}" for role in roles}
    too_long = [name for name in names.values() if len(name) > 63]
    if too_long:
        raise ValueError(f"template database names exceed Postgres' 63 characters: {too_long}")
    return names


def _lock_key(fingerprint: str) -> int:
    return int.from_bytes(bytes.fromhex(fingerprint[:8]), "big", signed=True)


def databases_by_role() -> dict[str, str]:
    """The role and name of each test database the session uses. Call it before setup renames the aliases."""
    names: dict[str, str] = {}
    test_databases, _mirrors = get_unique_databases_and_mirrors(None)
    for _database_name, aliases in test_databases.values():
        alias = sorted(aliases)[0]
        role = alias.removesuffix(PRODUCT_WRITER_ALIAS_SUFFIX)
        settings_dict = connections[alias].settings_dict
        names[role] = settings_dict["TEST"]["NAME"] or TEST_DATABASE_PREFIX + settings_dict["NAME"]
    names[PERSONS_ROLE] = names[DEFAULT_ROLE] + "_persons"
    return names


@contextmanager
def migrate_skipped() -> Iterator[None]:
    """Make Django's test database setup skip `migrate` for databases a template already migrated.

    `create_test_db` imports `call_command` when it runs, so it picks up this replacement. The other steps
    of `setup_databases` still run: the alias renames, mirrors, serialization and `createcachetable`.
    """
    original = management.call_command

    def call_command_without_migrate(command_name: BaseCommand | str, *args: Any, **options: Any) -> str:
        if command_name == "migrate":
            return ""
        return original(command_name, *args, **options)

    with mock.patch.object(management, "call_command", call_command_without_migrate):
        yield


class TemplateCache:
    def __init__(
        self,
        *,
        inputs: SchemaInputs,
        test_databases: Mapping[str, str],
        connection_options: Mapping[str, Any],
        report: Callable[[str], None],
    ) -> None:
        self.inputs = inputs
        self.fingerprint = inputs.fingerprint
        self.test_databases = dict(test_databases)
        self.templates = template_names(self.fingerprint, self.test_databases)
        self.connection_options = dict(connection_options)
        self.report = report
        self.started_at = time.time()
        self.based_on: str | None = None
        self.admin = self._connect("postgres")
        self.admin.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(LOCK_TIMEOUT)))

    def __enter__(self) -> TemplateCache:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        # Closing the session releases every advisory lock it holds.
        self.admin.close()

    def _connect(self, dbname: str) -> psycopg.Connection[Any]:
        return psycopg.connect(
            dbname=dbname, autocommit=True, application_name="posthog-test-db-template-cache", **self.connection_options
        )

    def _comments(self, names: Iterable[str]) -> dict[str, str | None]:
        rows = self.admin.execute(
            "SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = ANY(%s)",
            [list(names)],
        ).fetchall()
        return dict(rows)

    def _set_label(self, name: str, label: TemplateLabel) -> None:
        self.admin.execute(
            sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(name), sql.Literal(label.to_comment()))
        )

    def _drop(self, names: Iterable[str]) -> None:
        for name in names:
            self.admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))

    def _migration_rows(self, dbname: str) -> int:
        with self._connect(dbname) as connection:
            row = connection.execute("SELECT count(*) FROM django_migrations").fetchone()
        return int(row[0]) if row else 0

    def test_databases_match(self) -> bool:
        """Whether the test databases already hold this checkout's set-up schema."""
        existing = self._comments(self.test_databases.values())
        if set(existing) != set(self.test_databases.values()):
            return False
        label = TemplateLabel.from_comment(existing[self.test_databases[DEFAULT_ROLE]])
        if label is None or label.fingerprint != self.fingerprint:
            return False
        # A `migrate` run outside this cache, for example with the cache turned off, keeps the label.
        return self._migration_rows(self.test_databases[DEFAULT_ROLE]) == label.migration_rows

    def drop_test_databases(self) -> None:
        connections.close_all()
        self._drop(self.test_databases.values())

    def forget_test_databases(self) -> None:
        """Remove the label of the test databases, so that no later session trusts them as they are."""
        self.admin.execute(
            sql.SQL("COMMENT ON DATABASE {} IS NULL").format(sql.Identifier(self.test_databases[DEFAULT_ROLE]))
        )

    def clone_exact_template(self, *, built_after: float = 0.0) -> bool:
        """Clone this fingerprint's template, if it exists, into the test databases."""
        key = _lock_key(self.fingerprint)
        self.admin.execute("SELECT pg_advisory_lock_shared(%s, %s)", [LOCK_NAMESPACE, key])
        try:
            label = self._complete_label(self.fingerprint, self.templates)
            if label is None or label.built_at < built_after:
                return False
            self._clone(self.templates, label, roles=self.test_databases)
            self._set_label(self.test_databases[DEFAULT_ROLE], label)
            return True
        finally:
            self.admin.execute("SELECT pg_advisory_unlock_shared(%s, %s)", [LOCK_NAMESPACE, key])

    def lock_for_build(self) -> None:
        # Held until the session closes, so that a second process that builds the same fingerprint waits
        # and then clones the template this one saves.
        self.admin.execute("SELECT pg_advisory_lock(%s, %s)", [LOCK_NAMESPACE, _lock_key(self.fingerprint)])

    def prepare_build(self, *, use_base: bool) -> None:
        """Replace the test databases with the closest compatible template, or drop them for a full build."""
        self._drop(self.test_databases.values())
        if not use_base:
            return
        for fingerprint, label in self._templates_by_preference():
            if fingerprint == self.fingerprint or not self.inputs.extends(label):
                continue
            key = _lock_key(fingerprint)
            self.admin.execute("SELECT pg_advisory_lock_shared(%s, %s)", [LOCK_NAMESPACE, key])
            try:
                names = template_names(fingerprint, self.test_databases)
                locked_label = self._complete_label(fingerprint, names)
                if locked_label is None:
                    continue
                # Django builds the product databases from the current models (`MIGRATE: False`), so `migrate`
                # cannot bring an older copy forward. Leaving them out makes Django create them fresh.
                self._clone(names, locked_label, roles=[DEFAULT_ROLE, PERSONS_ROLE])
            finally:
                self.admin.execute("SELECT pg_advisory_unlock_shared(%s, %s)", [LOCK_NAMESPACE, key])
            self.based_on = fingerprint
            self.report(f"test database: migrating forward from template {fingerprint[:NAME_FINGERPRINT_LENGTH]}")
            return

    def save_template(self) -> None:
        """Label the test databases and snapshot them as this fingerprint's template. Call before any test."""
        connections.close_all()
        label = TemplateLabel.for_inputs(
            self.inputs,
            roles=self.test_databases,
            migration_rows=self._migration_rows(self.test_databases[DEFAULT_ROLE]),
        )
        self._set_label(self.test_databases[DEFAULT_ROLE], label)
        self._drop_template_set(self.fingerprint)
        for role, template in self.templates.items():
            self.admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(template), sql.Identifier(self.test_databases[role])
                )
            )
            # No session can open on a template then, so no session can make a later clone fail.
            self.admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(sql.Identifier(template)))
        # The label on the main template marks the set as complete, so it is written last.
        self._set_label(self.templates[DEFAULT_ROLE], label)
        self.report(f"test database: saved template {self.fingerprint[:NAME_FINGERPRINT_LENGTH]}")

    def collect_garbage(self) -> None:
        """Drop all but the most recently used templates, and any incomplete set that nobody is building."""
        keep = {fingerprint for fingerprint, _label in self._templates_by_recent_use()[:TEMPLATES_TO_KEEP]}
        keep.add(self.fingerprint[:NAME_FINGERPRINT_LENGTH])
        for short_fingerprint in self._template_fingerprints() - keep:
            key = _lock_key(short_fingerprint)
            acquired = self.admin.execute("SELECT pg_try_advisory_lock(%s, %s)", [LOCK_NAMESPACE, key]).fetchone() == (
                True,
            )
            if not acquired:
                continue
            try:
                self._drop_template_set(short_fingerprint)
            finally:
                self.admin.execute("SELECT pg_advisory_unlock(%s, %s)", [LOCK_NAMESPACE, key])

    def _complete_label(self, fingerprint: str, names: Mapping[str, str]) -> TemplateLabel | None:
        comments = self._comments(names.values())
        label = TemplateLabel.from_comment(comments.get(names[DEFAULT_ROLE]))
        if label is None or label.fingerprint[:NAME_FINGERPRINT_LENGTH] != fingerprint[:NAME_FINGERPRINT_LENGTH]:
            return None
        if set(label.roles) != set(names) or set(comments) != set(names.values()):
            return None
        return label

    def _clone(self, templates: Mapping[str, str], label: TemplateLabel, *, roles: Iterable[str]) -> None:
        self._drop(self.test_databases.values())
        for role in roles:
            self.admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(self.test_databases[role]), sql.Identifier(templates[role])
                )
            )
        self._set_label(templates[DEFAULT_ROLE], label.touched())

    def _template_rows(self) -> list[tuple[str, str | None]]:
        return self.admin.execute(
            "SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database WHERE starts_with(datname, %s)",
            [TEMPLATE_PREFIX],
        ).fetchall()

    def _template_fingerprints(self) -> set[str]:
        prefix_length = len(TEMPLATE_PREFIX)
        return {name[prefix_length : prefix_length + NAME_FINGERPRINT_LENGTH] for name, _ in self._template_rows()}

    def _templates_by_recent_use(self) -> list[tuple[str, TemplateLabel]]:
        labelled = []
        for name, comment in self._template_rows():
            label = TemplateLabel.from_comment(comment)
            if label is not None and name == template_names(label.fingerprint, [DEFAULT_ROLE])[DEFAULT_ROLE]:
                labelled.append((label.fingerprint[:NAME_FINGERPRINT_LENGTH], label))
        return sorted(labelled, key=lambda item: item[1].used_at, reverse=True)

    def _templates_by_preference(self) -> list[tuple[str, TemplateLabel]]:
        templates = [(label.fingerprint, label) for _short, label in self._templates_by_recent_use()]
        return sorted(
            templates,
            key=lambda item: (sum(summary.count for summary in item[1].migration_sets.values()), item[1].used_at),
            reverse=True,
        )

    def _drop_template_set(self, fingerprint: str) -> None:
        main = f"{TEMPLATE_PREFIX}{fingerprint[:NAME_FINGERPRINT_LENGTH]}"
        names = [name for name, _comment in self._template_rows() if name == main or name.startswith(f"{main}_")]
        # The main template goes first, so that a set that fails halfway reads as incomplete.
        self._drop(sorted(names, key=lambda name: name != main))


def _reuse_or_clone(cache: TemplateCache, *, force_rebuild: bool) -> bool:
    """Return whether the test databases now hold this fingerprint. Otherwise hold the build lock."""
    if not force_rebuild:
        if cache.test_databases_match():
            return True
        if cache.clone_exact_template():
            cache.report(f"test database: cloned template {cache.fingerprint[:NAME_FINGERPRINT_LENGTH]}")
            return True
    cache.lock_for_build()
    # Another session can have saved the template while this one waited for the lock. With --create-db,
    # only a template built after this session started counts, so that xdist workers rebuild it once.
    if cache.clone_exact_template(built_after=cache.started_at if force_rebuild else 0.0):
        cache.report(f"test database: cloned template {cache.fingerprint[:NAME_FINGERPRINT_LENGTH]}")
        return True
    return False


def setup_test_databases(
    *,
    force_rebuild: bool,
    run_django_setup: Callable[[bool], None],
    provision_postgres: Callable[[], None],
    setup_sources: Sequence[str],
    report: Callable[[str], None],
) -> bool:
    """Set up the test databases through the template cache. Return whether Postgres is fully provisioned.

    `run_django_setup(skip_migrate)` runs Django's test database setup. `provision_postgres` runs the setup
    steps after it that the template captures: the persons database and the seed data. When this returns
    False, the cache failed before it built anything, and the caller provisions Postgres the usual way.
    """

    try:
        db_settings = connections[DEFAULT_ROLE].settings_dict
        connection_options = {
            key: value
            for key, value in {
                "host": db_settings.get("HOST"),
                "port": db_settings.get("PORT"),
                "user": db_settings.get("USER"),
                "password": db_settings.get("PASSWORD"),
            }.items()
            if value
        }
        cache = TemplateCache(
            inputs=read_schema_inputs(Path(settings.BASE_DIR), setup_sources),
            test_databases=databases_by_role(),
            connection_options=connection_options,
            report=report,
        )
    except Exception as error:
        failure: BaseException = error
    else:
        with cache:
            try:
                reused = _reuse_or_clone(cache, force_rebuild=force_rebuild)
                if not reused:
                    cache.prepare_build(use_base=not force_rebuild)
            except Exception as error:
                failure = error
                with suppress(Exception):
                    cache.forget_test_databases()
            else:
                if reused:
                    try:
                        run_django_setup(True)
                    except BaseException:
                        # Django has renamed the aliases by now, so a second setup cannot run in this session.
                        with suppress(Exception):
                            cache.forget_test_databases()
                        raise
                    return True
                try:
                    run_django_setup(False)
                    provision_postgres()
                except BaseException:
                    # The half-built databases are dropped. There is no fallback to a full build here, because a
                    # broken migration fails a full build too, only many minutes later.
                    with suppress(Exception):
                        cache.drop_test_databases()
                    hint = "; --create-db builds without a template" if cache.based_on else ""
                    report(f"test database setup failed, so the test databases were dropped{hint}")
                    raise
                try:
                    cache.save_template()
                    cache.collect_garbage()
                except Exception as error:
                    report(f"test database template was not saved: {type(error).__name__}: {error}")
                return True

    # The fallback runs after the cache session closed, so it holds no lock while it builds.
    report(f"test database template cache failed, so the full setup runs: {type(failure).__name__}: {failure}")
    run_django_setup(False)
    return False
