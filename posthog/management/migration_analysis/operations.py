"""Operation-specific analyzers for Django migration operations."""

import re
from typing import Any, Optional

from django.db import migrations, models
from django.db.migrations.state import ProjectState

from posthog.management.migration_analysis.alter_field_sql import AlterFieldSql
from posthog.management.migration_analysis.live_catalog import LiveColumnDependents
from posthog.management.migration_analysis.models import OperationRisk
from posthog.management.migration_analysis.utils import (
    VolatileFunctionDetector,
    check_drop_properly_staged,
    sql_run_at_migration_time,
    state_before_migration,
)

# Base URL for migration safety documentation
SAFE_MIGRATIONS_DOCS_URL = (
    "https://github.com/PostHog/posthog/blob/master/docs/published/handbook/engineering/safe-django-migrations.md"
)

# Callables that return an empty or zero value, so one call stands for every row.
_CONSTANT_CALLABLE_DEFAULTS = (list, dict, set, tuple, frozenset, str, int, float, bool)


def is_unmanaged_model(op, migration, unapplied_migrations=None) -> bool:
    """Check if operation should be skipped due to managed=False.

    Skip if:
    1. Operation explicitly declares managed=False (e.g., AlterModelOptions, CreateModel)
    2. Model is currently managed=False in app registry (Django won't execute DDL)

    Otherwise analyze normally.

    Args:
        op: Migration operation
        migration: Current migration object
        unapplied_migrations: Unused, kept for signature compatibility
    """
    # Case 1: Operation explicitly declares managed=False
    if hasattr(op, "options") and op.options.get("managed") is False:
        return True

    # Case 2: Check if model is currently managed=False
    model_name = getattr(op, "model_name", None) or getattr(op, "name", None)
    if model_name and migration:
        try:
            from django.apps import apps

            model = apps.get_model(migration.app_label, model_name)
            if model._meta.managed is False:
                return True
        except LookupError:
            # Model not found in app registry - likely a third-party app or model no longer exists
            # Skip the check and let the operation be analyzed normally
            pass

    return False


class OperationAnalyzer:
    """Base class for operation-specific analyzers"""

    operation_type: str
    default_score: int = 2

    def _state_before(self, migration) -> Optional[ProjectState]:
        return state_before_migration(migration)

    def _state_before_operation(self, op, migration) -> Optional[ProjectState]:
        """Django state just before this operation runs, or None when it cannot be rebuilt.

        Returns None for an operation nested in another operation, because its state is not the
        state of the migration's own operation list.
        """
        if migration is None:
            return None
        index = next((i for i, top_level_op in enumerate(migration.operations) if top_level_op is op), None)
        if index is None:
            return None
        state = self._state_before(migration)
        if state is None:
            return None
        state = state.clone()
        try:
            for earlier_op in migration.operations[:index]:
                earlier_op.state_forwards(migration.app_label, state)
        except Exception:
            return None
        return state

    def analyze(self, op) -> OperationRisk:
        """Override in subclasses to provide specific analysis logic"""
        return OperationRisk(
            type=self.operation_type,
            score=self.default_score,
            reason=f"{self.operation_type} operation",
            details={},
        )


class AddFieldAnalyzer(OperationAnalyzer):
    operation_type = "AddField"

    def analyze(self, op) -> OperationRisk:
        field = op.field

        # ManyToMany fields don't add a column to the model's table - they create a junction table
        # So there's no "NOT NULL without default" concern
        if isinstance(field, models.ManyToManyField):
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="Adding ManyToMany field is safe (creates separate junction table)",
                details={"model": op.model_name, "field": op.name},
            )

        # Only null=True matters for database safety (blank=True is just form validation)
        if field.null:
            return self._analyze_nullable_field(op)

        has_default = field.has_db_default() or field.default != models.NOT_PROVIDED
        if not has_default:
            return self._risk_not_null_no_default(op)

        if field.unique or field.primary_key:
            return self._risk_unique_with_default(op)

        # Django puts db_default in the ADD COLUMN and leaves the Python default out of the SQL.
        if field.has_db_default() and not isinstance(field._db_default_expression, models.Value):
            return self._risk_function_db_default(op, field)

        if field.db_index:
            return self._risk_indexed_with_default(op)

        if field.has_db_default():
            return self._risk_constant_default(op)

        return self._analyze_not_null_with_default(op, field)

    def _analyze_nullable_field(self, op) -> OperationRisk:
        """Nullable fields require brief lock but no table rewrite."""
        return OperationRisk(
            type=self.operation_type,
            score=1,
            reason="Adding nullable field requires brief lock",
            details={"model": op.model_name, "field": op.name},
            guidance=f"""This operation doesn't rewrite the table, but it needs an ACCESS EXCLUSIVE lock.

While the lock request waits behind running queries, every new query on the table waits behind it, until `lock_timeout` cancels the request. Each deploy retry repeats that wait. On a busy table this queues traffic.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#altering-hot-tables)""",
        )

    def _risk_not_null_no_default(self, op) -> OperationRisk:
        """NOT NULL without default requires table rewrite with lock."""
        return OperationRisk(
            type=self.operation_type,
            score=5,
            reason="Adding NOT NULL field without default locks table",
            details={"model": op.model_name, "field": op.name},
            guidance=f"""Add NOT NULL fields in 3 phases:
1. Add column as nullable, deploy
2. Backfill data for all rows
3. Add NOT NULL constraint, deploy

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-not-null-columns)""",
        )

    def _risk_unique_with_default(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=5,
            reason="Adding unique NOT NULL field with a default fails on a table with 2+ rows",
            details={"model": op.model_name, "field": op.name},
            guidance=f"""Every existing row gets the same default value, so the unique index fails as soon as the table has two rows. The index is also built without CONCURRENTLY, which blocks writes. Deploy in 3 phases:
1. Add column as nullable, deploy
2. Backfill a distinct value for every row
3. Add the unique index concurrently and the NOT NULL constraint, deploy

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-not-null-columns)""",
        )

    def _risk_indexed_with_default(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=3,
            reason="Adding indexed field builds the index without CONCURRENTLY, which blocks writes to the table",
            details={"model": op.model_name, "field": op.name},
            guidance=f"""Django creates the db_index index in the same migration with a plain CREATE INDEX. On a large table that blocks writes until the build finishes. Add the field with db_index=False, then add the index with `SafeAddIndexConcurrently` in a later migration.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-indexes)""",
        )

    def _risk_function_db_default(self, op, field) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=5,
            reason="Adding NOT NULL field with a database function as db_default: Postgres evaluates it per row if it is volatile",
            details={"model": op.model_name, "field": op.name, "db_default": str(field.db_default)},
            guidance=f"""Postgres keeps the table as it is only for a non-volatile default. A volatile function (`gen_random_uuid()`, `random()`, `clock_timestamp()`) rewrites the whole table under an ACCESS EXCLUSIVE lock. A stable one such as `now()` does not. If the function is volatile, deploy in 3 phases:
1. Add column as nullable, deploy
2. Backfill data for all rows
3. Add NOT NULL constraint, deploy

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-not-null-columns)""",
        )

    def _analyze_not_null_with_default(self, op, field) -> OperationRisk:
        """Analyze NOT NULL field with default value."""
        if not callable(field.default):
            return self._risk_constant_default(op)

        return self._analyze_callable_default(op, field)

    def _risk_constant_default(self, op) -> OperationRisk:
        """Constant defaults are safe in PostgreSQL 11+."""
        return OperationRisk(
            type=self.operation_type,
            score=1,
            reason="Adding NOT NULL field with constant default (safe in PG11+)",
            details={"model": op.model_name, "field": op.name},
        )

    def _analyze_callable_default(self, op, field) -> OperationRisk:
        """Analyze callable defaults (functions).

        Django calls the function once (effective_default), adds the column with that value as a
        constant DEFAULT, and then drops the default. Postgres 11+ stores the constant without a
        rewrite, so the risk is not the lock: it is that every existing row gets the same value.
        """
        default_name = getattr(field.default, "__name__", str(field.default))
        details = {"model": op.model_name, "field": op.name, "default": default_name}

        if field.default in _CONSTANT_CALLABLE_DEFAULTS:
            return self._risk_constant_default(op)

        if VolatileFunctionDetector.is_volatile(default_name):
            return OperationRisk(
                type=self.operation_type,
                score=2,
                reason=f"Adding NOT NULL field with volatile default ({default_name}): every existing row gets the same value",
                details=details,
                guidance=f"""Django calls `{default_name}()` once, so every existing row gets the same value (one uuid, or the time the migration ran). New rows get their own value. The table is not rewritten.

If existing rows need their own values, add the column as nullable, backfill it, then add NOT NULL.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-not-null-columns)""",
            )

        return OperationRisk(
            type=self.operation_type,
            score=2,
            reason=f"Adding NOT NULL field with callable default ({default_name}): every existing row gets the value of one call",
            details=details,
        )


class RemoveFieldAnalyzer(OperationAnalyzer):
    operation_type = "RemoveField"
    default_score = 5

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=5,
            reason="Dropping column breaks backwards compatibility and can't rollback",
            details={"model": op.model_name, "field": op.name},
            guidance=f"""Django names every model field in every SELECT it writes, so this drops the column in the same deploy that stops the code asking for it. Pods still on the old release fail every query against the table.

Consider leaving the column in place. An unused column costs little and keeps its data.

To retire the field, take it out of the ORM first and leave the column:
- `deprecate_field(...)` from `posthog.migration_helpers` keeps the field on the model and writes no migration. Not for a foreign key: with no migration there is nowhere to drop the constraint
- `untrack_field(...)` from `posthog.migration_helpers` replaces this RemoveField with a state-only migration. A foreign key needs this one, with `DropForeignKey(...)` beside it

To drop the column for real, use `untrack_field(...)` here, then `RunSQL ... DROP COLUMN IF EXISTS` in a following migration. This analyzer validates that shape on its own.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-columns)""",
        )


class DeleteModelAnalyzer(OperationAnalyzer):
    operation_type = "DeleteModel"
    default_score = 5

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=5,
            reason="Dropping table breaks backwards compatibility and can't rollback",
            details={"model": op.name},
            guidance=f"""Use SeparateDatabaseAndState for multi-phase drops:
1. Remove model from Django state (state_operations only)
2. Wait at least one full deployment cycle
3. Optionally drop table with RunSQL

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-tables)""",
        )


class AlterFieldAnalyzer(OperationAnalyzer):
    operation_type = "AlterField"
    default_score = 3

    def analyze(self, op, migration=None, loader=None) -> OperationRisk:
        details = {"model": op.model_name, "field": op.name, "field_type": op.field.__class__.__name__}
        sql = self._emitted_sql(op, migration)
        if sql is None:
            return OperationRisk(
                type=self.operation_type,
                score=3,
                reason="Field alteration may cause table locks or data loss (check if changing type or constraints)",
                details=details,
            )

        if not sql.statements:
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="Field alteration runs no SQL",
                details=details,
            )

        risky_part = sql.first_risky_part()
        if risky_part is not None:
            return OperationRisk(
                type=self.operation_type,
                score=3,
                reason=sql.risk_reason(risky_part),
                details={**details, "sql": sql.statements},
            )

        if sql.changes_column_type() and self._unapplied_sql_names_table(sql.table, migration, loader):
            return OperationRisk(
                type=self.operation_type,
                score=3,
                reason=f"Column type change ({sql.old_type} to {sql.new_type}) needs no rewrite, but raw SQL in a migration that is not applied yet names {sql.table}, or the analyzer could not list those migrations. An index, constraint or view it creates is in neither the model state nor the live database",
                details={**details, "sql": sql.statements},
            )

        # Model state misses indexes that raw SQL created, so a type change also checks the live catalog.
        if sql.changes_column_type() and LiveColumnDependents.may_exist(migration.app_label, sql.table, sql.column):
            return OperationRisk(
                type=self.operation_type,
                score=3,
                reason=f"Column type change ({sql.old_type} to {sql.new_type}) needs no rewrite, but the live database has an index, constraint or view on the column, or the analyzer could not check it. Postgres rebuilds an expression or partial index on the column",
                details={**details, "sql": sql.statements},
            )

        return OperationRisk(
            type=self.operation_type,
            score=1,
            reason="Field alteration changes only the catalog (no rewrite, no scan)",
            details={**details, "sql": sql.statements},
            guidance=f"""DROP NOT NULL, DROP DEFAULT, and a longer varchar or varchar to text change only the catalog. They still need a brief ACCESS EXCLUSIVE lock.

While the lock request waits behind running queries, every new query on the table waits behind it, until `lock_timeout` cancels the request. On a busy table this queues traffic.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#altering-hot-tables)""",
        )

    def _unapplied_sql_names_table(self, table: str, migration, loader) -> bool:
        """True when a RunSQL in this migration, or in another migration of the run that is not applied yet, names the table.

        The live catalog only has the base branch's schema, so raw SQL earlier in the same PR is invisible
        to it. Without a loader only this migration is checked. A loader that cannot list its applied
        migrations returns True.
        """
        pending = [migration]
        if loader is not None:
            applied = getattr(loader, "applied_migrations", None)
            if not isinstance(applied, dict):
                return True
            pending.extend(loader.graph.nodes[key] for key in loader.graph.nodes if key not in applied)
        table = table.lower()
        operations = [op for pending_migration in pending for op in pending_migration.operations]
        while operations:
            op = operations.pop()
            operations.extend(getattr(op, "database_operations", None) or [])
            if isinstance(op, migrations.RunSQL) and table in str(op.sql).lower():
                return True
        return False

    def _emitted_sql(self, op, migration) -> Optional[AlterFieldSql]:
        """The SQL this AlterField runs, rebuilt from the state the migration leaves it in."""
        state = self._state_before_operation(op, migration)
        if state is None:
            return None
        return AlterFieldSql.collect(state, migration.app_label, op)


class RenameFieldAnalyzer(OperationAnalyzer):
    operation_type = "RenameField"
    default_score = 4

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=4,
            reason="Renaming column breaks old code during deployment",
            details={"model": op.model_name, "old": op.old_name, "new": op.new_name},
            guidance=f"""Don't rename columns in production. Use `db_column` to map a better Python name to the existing database column instead.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#renaming-columns)""",
        )


class RenameModelAnalyzer(OperationAnalyzer):
    operation_type = "RenameModel"
    default_score = 4

    def analyze(self, op, migration=None) -> OperationRisk:
        # Check if model has explicit db_table set (makes rename safe)
        has_db_table, db_table_name = self._check_db_table_set(op, migration)

        if has_db_table:
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="Model rename is safe (db_table explicitly set, no table rename)",
                details={"old": op.old_name, "new": op.new_name, "db_table": db_table_name},
                guidance=f"""✅ Safe rename: Model has explicit `db_table` in Meta, so the database table name doesn't change. Only Python code references change.""",
            )

        return OperationRisk(
            type=self.operation_type,
            score=4,
            reason="Renaming table breaks old code during deployment",
            details={"old": op.old_name, "new": op.new_name},
            guidance=f"""Don't rename tables in production - accept the original name. Renaming creates significant complexity and risk for minimal benefit.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#renaming-tables)""",
        )

    def _check_db_table_set(self, op, migration) -> tuple[bool, str | None]:
        """
        Check if the model rename is safe (table name doesn't change).

        Django's RenameModel compares old_model._meta.db_table vs new_model._meta.db_table.
        If they're the same, alter_db_table is a no-op.

        This checks:
        1. Try to get both old and new model from registry
        2. Compare their db_table values
        3. Only return SAFE if both have same db_table

        We try both old and new model names since either might exist in the app registry:
        - Old name exists: before migration is applied
        - New name exists: after migration is applied or in test environment

        Returns:
            tuple: (is_safe_rename, db_table_name)
        """
        if not migration:
            return (False, None)

        try:
            from django.apps import apps

            app_label = migration.app_label

            # Try to get db_table from both old and new models
            old_db_table = None
            new_db_table = None

            # Try old model name
            try:
                old_model = apps.get_model(app_label, op.old_name)
                # Use model._meta.model_name which has proper formatting (e.g., "task_progress" not "taskprogress")
                auto_generated_for_old = f"{app_label}_{old_model._meta.model_name}"
                # Only consider it if db_table is explicitly set (differs from auto-generated)
                if old_model._meta.db_table != auto_generated_for_old:
                    old_db_table = old_model._meta.db_table
            except LookupError:
                pass

            # Try new model name
            try:
                new_model = apps.get_model(app_label, op.new_name)
                # Use model._meta.model_name which has proper formatting
                auto_generated_for_new = f"{app_label}_{new_model._meta.model_name}"
                # Only consider it if db_table is explicitly set (differs from auto-generated)
                if new_model._meta.db_table != auto_generated_for_new:
                    new_db_table = new_model._meta.db_table
            except LookupError:
                pass

            # If we found both and they match, it's safe
            if old_db_table and new_db_table and old_db_table == new_db_table:
                return (True, old_db_table)

            # If we only found one model with explicit db_table, assume it's the same
            # (common case: before/after migration, only one model exists)
            if old_db_table or new_db_table:
                return (True, old_db_table or new_db_table)

            # Neither model found or no explicit db_table
            return (False, None)
        except Exception:
            # If anything goes wrong, assume not safe
            return (False, None)


class AlterModelTableAnalyzer(OperationAnalyzer):
    operation_type = "AlterModelTable"
    default_score = 4

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=4,
            reason="Changing table name breaks old code during deployment",
            details={},
        )


class AddIndexAnalyzer(OperationAnalyzer):
    operation_type = "AddIndex"
    default_score = 0

    def analyze(self, op) -> OperationRisk:
        model_name = getattr(op, "model_name", None)
        if hasattr(op, "index"):
            concurrent = getattr(op.index, "concurrent", False)
            if not concurrent:
                return OperationRisk(
                    type=self.operation_type,
                    score=4,
                    reason="Non-concurrent index creation locks table",
                    details={"model": model_name},
                    guidance=f"""Use AddIndexConcurrently for existing large tables (requires atomic=False).

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-indexes)""",
                )
        return OperationRisk(
            type=self.operation_type,
            score=0,
            reason="Concurrent index is safe",
            details={"model": model_name},
        )


class AddIndexConcurrentlyAnalyzer(OperationAnalyzer):
    """Analyzer for AddIndexConcurrently.

    Non-blocking, but NOT idempotent: it emits a bare CREATE INDEX CONCURRENTLY
    with no IF NOT EXISTS and no way to disable lock_timeout. Under the deploy
    retry loop a single lock_timeout cancellation leaves an invalid index and
    every retry then fails with "relation already exists". ConcurrentIndexIdempotencyPolicy
    blocks this; the score here keeps the per-operation report consistent.
    """

    operation_type = "AddIndexConcurrently"
    default_score = 2

    def analyze(self, op) -> OperationRisk:
        model_name = getattr(op, "model_name", None)
        return OperationRisk(
            type=self.operation_type,
            score=2,
            reason="AddIndexConcurrently is non-idempotent (bare CREATE INDEX CONCURRENTLY, no lock_timeout control)",
            details={"model": model_name},
            guidance=f"""Don't use AddIndexConcurrently. It emits CREATE INDEX CONCURRENTLY with no IF NOT EXISTS and cannot set lock_timeout, so a single lock-timeout cancellation during deploy leaves an invalid index and every bin/migrate retry then fails with "relation already exists".

Use RunSQL wrapped in SeparateDatabaseAndState:

    migrations.SeparateDatabaseAndState(
        state_operations=[migrations.AddIndex(...)],
        database_operations=[migrations.RunSQL(
            sql="SET lock_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS my_idx ON my_table (col);",
            reverse_sql="DROP INDEX CONCURRENTLY IF EXISTS my_idx;",
        )],
    )

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-indexes)""",
        )


class ExtensionAnalyzer(OperationAnalyzer):
    """Analyzer for `CREATE EXTENSION` operations. CREATE EXTENSION takes an
    `AccessExclusiveLock` only on `pg_extension` itself (not on user tables),
    is idempotent with `IF NOT EXISTS`, and Django's wrappers emit that form.
    Safe under live workloads."""

    default_score = 0

    def analyze(self, op) -> OperationRisk:
        op_type = op.__class__.__name__
        ext_name = getattr(op, "name", None) or op_type.replace("Extension", "").lower()
        return OperationRisk(
            type=op_type,
            score=0,
            reason=f"Postgres extension creation is safe ({ext_name})",
            details={"extension": ext_name},
        )


class AddConstraintAnalyzer(OperationAnalyzer):
    operation_type = "AddConstraint"
    default_score = 3

    def analyze(self, op) -> OperationRisk:
        model_name = getattr(op, "model_name", None)
        return OperationRisk(
            type=self.operation_type,
            score=3,
            reason="Adding constraint may lock table (use NOT VALID pattern)",
            details={"model": model_name},
            guidance=f"""Add constraints in 2 phases without locking, using the PostHog helpers:
1. AddConstraintNotValid (instant, validates new rows only, no table scan)
2. ValidateConstraint in a separate migration (scans table with non-blocking lock)

    from posthog.migration_helpers import AddConstraintNotValid, ValidateConstraint

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-constraints)""",
        )


class RunSQLAnalyzer(OperationAnalyzer):
    operation_type = "RunSQL"
    default_score = 2

    def _parse_override_comment(self, op) -> str | None:
        """
        Parse migration-analyzer override comments from SQL.

        Expected format:
        -- migration-analyzer: safe reason=justification here
        or
        # migration-analyzer: safe reason=justification here

        Returns the reason string if valid override found, None otherwise.
        """
        sql = str(op.sql)

        # Look for override comment (-- or # style)
        override_pattern = r"(?:--|#)\s*migration-analyzer:\s*safe\s+reason=(.+?)(?:\n|$)"
        match = re.search(override_pattern, sql, re.IGNORECASE)

        if match:
            return match.group(1).strip()
        return None

    def analyze(self, op, migration: Optional[Any] = None, loader: Optional[Any] = None) -> OperationRisk:
        # Parse override from original SQL (before stripping comments)
        override = self._parse_override_comment(op)

        # Strip comments before detecting SQL keywords to avoid false matches
        sql_original = str(op.sql)
        sql_without_comments = re.sub(r"--[^\n]*", "", sql_original)  # Remove -- comments
        sql_without_comments = re.sub(r"#[^\n]*", "", sql_without_comments)  # Remove # comments
        sql = sql_run_at_migration_time(sql_without_comments).upper()

        # CREATE EXTENSION takes a lock only on pg_extension, not on user tables.
        # Django's typed wrappers (TrigramExtension etc.) emit IF NOT EXISTS, so
        # safe under live load.
        if re.search(r"\bCREATE\s+EXTENSION\b", sql):
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="CREATE EXTENSION is safe (locks pg_extension only, not user tables)",
                details={"sql": sql},
            )

        # Check for CONCURRENTLY operations first (these are safe)
        # This must come before DROP check to avoid flagging DROP INDEX CONCURRENTLY as dangerous
        if "CONCURRENTLY" in sql:
            if "CREATE" in sql and "INDEX" in sql:
                if "IF NOT EXISTS" in sql:
                    return OperationRisk(
                        type=self.operation_type,
                        score=1,
                        reason="CREATE INDEX CONCURRENTLY is safe (non-blocking)",
                        details={"sql": sql},
                        guidance="Prefer `SafeAddIndexConcurrently` (or the raw-SQL `CreateIndexConcurrently`) from posthog.migration_helpers. IF NOT EXISTS matches by name, not validity, so this raw form skips past an `indisvalid = false` leftover from an interrupted build and never rebuilds it; the helpers detect and rebuild it. If you keep the raw form, also prefix with `SET lock_timeout = 0; SET statement_timeout = 0;` so neither the deploy lock_timeout nor a configured statement_timeout can cancel the build in the first place.",
                    )
                return OperationRisk(
                    type=self.operation_type,
                    score=2,
                    reason="CREATE INDEX CONCURRENTLY is safe (non-blocking)",
                    details={"sql": sql},
                    guidance='Make this idempotent and uncancellable: `SET lock_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS ...`. Without IF NOT EXISTS, a cancelled build leaves an invalid index and every bin/migrate retry fails with "relation already exists".',
                )
            elif "DROP" in sql and "INDEX" in sql:
                if "IF EXISTS" in sql:
                    return OperationRisk(
                        type=self.operation_type,
                        score=1,
                        reason="DROP INDEX CONCURRENTLY is safe (non-blocking)",
                        details={"sql": sql},
                    )
                return OperationRisk(
                    type=self.operation_type,
                    score=2,
                    reason="DROP INDEX CONCURRENTLY is safe (non-blocking)",
                    details={"sql": sql},
                    guidance="Add IF EXISTS for idempotency: DROP INDEX CONCURRENTLY IF EXISTS",
                )
            elif "REINDEX" in sql:
                return OperationRisk(
                    type=self.operation_type,
                    score=1,
                    reason="REINDEX CONCURRENTLY is safe (non-blocking)",
                    details={"sql": sql},
                )

        # Check for constraint operations (before general ALTER/DROP checks)
        if "ADD" in sql and "CONSTRAINT" in sql and "USING INDEX" in sql:
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="ADD CONSTRAINT ... USING INDEX is instant (just renames existing index to constraint)",
                details={"sql": sql},
                guidance="This operation only updates metadata - the index already exists and enforces uniqueness.",
            )

        if "ADD" in sql and "CONSTRAINT" in sql and "NOT VALID" in sql:
            return OperationRisk(
                type=self.operation_type,
                score=1,
                reason="ADD CONSTRAINT ... NOT VALID is safe (validates new rows only, no table scan)",
                details={"sql": sql},
                guidance="Follow up with VALIDATE CONSTRAINT in a later migration to check existing rows.",
            )

        if "VALIDATE" in sql and "CONSTRAINT" in sql:
            return OperationRisk(
                type=self.operation_type,
                score=2,
                reason="VALIDATE CONSTRAINT can be slow but non-blocking (allows reads/writes)",
                details={"sql": sql},
                guidance="Long-running on large tables but uses SHARE UPDATE EXCLUSIVE lock (allows normal operations).",
            )

        if "DROP" in sql and "CONSTRAINT" in sql:
            # Check for CASCADE which can be expensive
            if "CASCADE" in sql:
                return OperationRisk(
                    type=self.operation_type,
                    score=3,
                    reason="DROP CONSTRAINT CASCADE may be slow (drops dependent objects)",
                    details={"sql": sql},
                )
            return OperationRisk(
                type=self.operation_type,
                score=2,
                reason="DROP CONSTRAINT is fast but needs deployment safety review",
                details={"sql": sql},
                guidance=f"""⚠️ **Deployment Safety:** While `DROP CONSTRAINT` is instant (no table lock), dropping constraints can break running code during rolling deployments.

**Safe pattern:**
1. Ensure no running code relies on the constraint (uniqueness checks, foreign key validation, etc.)
2. If replacing with a new constraint, deploy the new one first
3. Wait at least one full deployment cycle before dropping the old constraint
4. Consider keeping unused constraints if removal risk outweighs benefits

**Common scenarios:**
- Dropping UNIQUE constraints: Ensure code handles potential duplicates
- Dropping FOREIGN KEY constraints: Ensure code doesn't assume referential integrity
- Replacing constraints: Add new → deploy → wait → drop old

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL})""",
            )

        # Bare ADD CONSTRAINT without NOT VALID or USING INDEX - needs warning
        # (Safe patterns like NOT VALID and USING INDEX are checked above and return early,
        # but being explicit here makes the logic clearer)
        if (
            re.search(r"\bADD\s+CONSTRAINT\b", sql, re.IGNORECASE)
            and "NOT VALID" not in sql
            and "USING INDEX" not in sql
        ):
            return OperationRisk(
                type=self.operation_type,
                score=4,
                reason="ADD CONSTRAINT without NOT VALID locks table during validation",
                details={"sql": sql},
                guidance=f"""Use NOT VALID pattern to avoid table locks:

1. Add constraint with NOT VALID (instant, no table scan):
   ALTER TABLE ... ADD CONSTRAINT ... NOT VALID

2. Validate in separate migration (non-blocking):
   ALTER TABLE ... VALIDATE CONSTRAINT ...

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-constraints)""",
            )

        # Check for metadata-only operations (safe and instant)
        if "COMMENT ON" in sql:
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="COMMENT ON is metadata-only (instant, no locks)",
                details={"sql": sql},
            )

        if "SET STATISTICS" in sql or "SET (FILLFACTOR" in sql:
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="Metadata-only operation (instant, no locks)",
                details={"sql": sql},
            )

        # Check for actual DROP TABLE/COLUMN statements (not just "DROP" anywhere like ON COMMIT DROP)
        if re.search(r"\bDROP\s+(TABLE|COLUMN)\b", sql, re.IGNORECASE):
            # Check for DROP COLUMN first (before DROP TABLE check)
            # ALTER TABLE ... DROP COLUMN can contain both "TABLE" and "DROP" keywords
            # Use regex to verify it's actually ALTER TABLE ... DROP COLUMN (not just "COLUMN" in table name)
            column_match = re.search(
                r'ALTER\s+TABLE\s+"?([a-zA-Z0-9_]+)"?\s+DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?"?([a-zA-Z0-9_]+)"?',
                sql,
            )

            if column_match:
                if migration and loader:
                    table_name = column_match.group(1).lower()
                    column_name = column_match.group(2).lower()

                    # Check if properly staged (field removed from state in prior migration)
                    if check_drop_properly_staged("column", table_name, migration, loader, field_name=column_name):
                        return OperationRisk(
                            type=self.operation_type,
                            score=2,
                            reason="DROP COLUMN IF EXISTS - properly staged (prior state removal found)",
                            details={"sql": sql, "table": table_name, "column": column_name},
                            guidance=f"""✅ **Validated staged drop:** Found prior SeparateDatabaseAndState that removed field from state.

Remaining checklist:
- Ensure all code references removed (models, serializers, API)
- Waited at least one full deployment cycle since state removal
- Verify column is not used in queries or indexes

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-columns)""",
                        )

                # Not properly staged or can't validate
                return OperationRisk(
                    type=self.operation_type,
                    score=5,
                    reason="DROP COLUMN - no prior state removal found",
                    details={"sql": sql},
                    guidance=f"""❌ **Missing state removal:** Could not find prior SeparateDatabaseAndState that removed this field.

Safe pattern requires:
1. Prior migration with SeparateDatabaseAndState removes field from Django state
2. All code references removed (models, serializers, API)
3. Wait at least one full deployment cycle
4. Then DROP COLUMN in later migration with RunSQL

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-columns)""",
                )

            # Special case: DROP TABLE IF EXISTS may be safe if following proper staging pattern
            if "TABLE" in sql and "IF EXISTS" in sql:
                # Extract table name from the DROP statement
                table_name_match = re.search(r'DROP\s+TABLE\s+IF\s+EXISTS\s+"?([a-zA-Z0-9_]+)"?', sql)
                if table_name_match and migration and loader:
                    table_name = table_name_match.group(1).lower()

                    # Check if properly staged (model removed from state in prior migration)
                    if check_drop_properly_staged("table", table_name, migration, loader):
                        return OperationRisk(
                            type=self.operation_type,
                            score=2,
                            reason="DROP TABLE IF EXISTS - properly staged (prior state removal found)",
                            details={"sql": sql, "table": table_name},
                            guidance=f"""⚠️ **Staged, but hand-written:** Found prior SeparateDatabaseAndState that removed model from state, so the staging is valid. Drop the table with `SafeDropTable` from posthog.migration_helpers instead of this raw DROP.

A raw `DROP TABLE` takes ACCESS EXCLUSIVE on the dropped table and on every table its foreign keys reference, one relation at a time. That order crosses the order of a live multi-table read, and the deadlock detector kills the read rather than the migration. A short `lock_timeout` does not change which session Postgres picks. `SafeDropTable` takes all of the locks up front under a budget derived from `deadlock_timeout`, so the migration loses the race instead.

Remaining checklist:
- Ensure all code references removed (API, models, imports)
- Waited at least one full deployment cycle since state removal
- No other models reference this table via foreign keys

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#drop-table-lock-order)""",
                        )

                # Not properly staged or can't validate
                return OperationRisk(
                    type=self.operation_type,
                    score=5,
                    reason="DROP TABLE IF EXISTS - no prior state removal found",
                    details={"sql": sql},
                    guidance=f"""❌ **Missing state removal:** Could not find prior SeparateDatabaseAndState that removed this model.

Safe pattern requires:
1. Prior migration with SeparateDatabaseAndState removes model from Django state
2. All code references removed (API, models, imports)
3. Wait at least one full deployment cycle
4. Then DROP TABLE in later migration

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-tables)""",
                )

            # Check if using IF EXISTS for other DROP operations (safer but still dangerous)
            if "IF EXISTS" in sql:
                return OperationRisk(
                    type=self.operation_type,
                    score=5,
                    reason="RunSQL with DROP is dangerous",
                    details={"sql": sql},
                    guidance="Good: using IF EXISTS makes this idempotent. Consider using DROP ... CONCURRENTLY for indexes to avoid locks.",
                )
            return OperationRisk(
                type=self.operation_type,
                score=5,
                reason="RunSQL with DROP is dangerous",
                details={"sql": sql},
            )
        elif re.search(r"\b(?:UPDATE|DELETE)\b", sql):
            # Check for developer override for small tables
            if override:
                return OperationRisk(
                    type=self.operation_type,
                    score=2,
                    reason=f"RunSQL with UPDATE/DELETE - developer override applied for small table",
                    details={
                        "sql": sql,
                        "override_reason": override,
                    },
                    guidance=f"""✅ **Developer override applied:**
Justification: {override}

Reviewer checklist:
- Verify table is actually small (<1000 rows typical)
- Confirm justification is valid
- Check no indexes will cause lock contention
- Ensure WHERE clause limits scope appropriately

If this override is incorrect, request batching:
- Batch size: 1,000-10,000 rows per batch
- Add pauses between batches
- Use WHERE clauses to limit scope
- Consider background jobs for very large updates (millions of rows)

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#running-data-migrations)""",
                )

            return OperationRisk(
                type=self.operation_type,
                score=4,
                reason="RunSQL with UPDATE/DELETE needs careful review for locking",
                details={"sql": sql},
                guidance=f"""Break large updates into batches to avoid long locks:
- Batch size: 1,000-10,000 rows per batch
- Add pauses between batches
- Use WHERE clauses to limit scope
- Consider background jobs for very large updates (millions of rows)

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#running-data-migrations)""",
            )
        elif "ALTER" in sql:
            return OperationRisk(
                type=self.operation_type,
                score=3,
                reason="RunSQL with ALTER may cause locks",
                details={"sql": sql},
            )
        elif "CREATE" in sql and "INDEX" in sql:
            # Non-concurrent index creation (would have been caught earlier if CONCURRENTLY)
            if "IF NOT EXISTS" in sql:
                return OperationRisk(
                    type=self.operation_type,
                    score=2,
                    reason="CREATE INDEX without CONCURRENTLY locks table",
                    details={"sql": sql},
                    guidance="Use CONCURRENTLY to avoid table locks: CREATE INDEX CONCURRENTLY IF NOT EXISTS",
                )
            # Missing IF NOT EXISTS - slightly higher score within NEEDS_REVIEW range
            return OperationRisk(
                type=self.operation_type,
                score=3,
                reason="CREATE INDEX without CONCURRENTLY locks table",
                details={"sql": sql},
                guidance="Use CREATE INDEX CONCURRENTLY to avoid table locks. Add IF NOT EXISTS for idempotency and safer retries.",
            )
        else:
            return OperationRisk(
                type=self.operation_type,
                score=2,
                reason="RunSQL operation needs review",
                details={"sql": sql},
            )


class RunPythonAnalyzer(OperationAnalyzer):
    operation_type = "RunPython"
    default_score = 2

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=2,
            reason="RunPython data migration needs review for performance",
            details={},
            guidance=f"""Use batching for large data migrations:
- Use `.iterator()` to avoid loading all rows into memory
- Use `.bulk_update()` instead of saving individual objects
- Batch size: 1,000-10,000 rows per batch
- Add pauses between batches
- Consider background jobs for very large updates (millions of rows)

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#running-data-migrations)""",
        )


class CreateModelAnalyzer(OperationAnalyzer):
    operation_type = "CreateModel"
    default_score = 0

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=0,
            reason="Creating new table is safe",
            details={"model": op.name},
        )


class AlterUniqueTogetherAnalyzer(OperationAnalyzer):
    operation_type = "AlterUniqueTogether"
    default_score = 3

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=3,
            reason="Altering unique constraints may lock table",
            details={},
        )


class AlterIndexTogetherAnalyzer(OperationAnalyzer):
    operation_type = "AlterIndexTogether"
    default_score = 3

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=3,
            reason="Altering indexes may lock table",
            details={},
        )


class RemoveIndexAnalyzer(OperationAnalyzer):
    operation_type = "RemoveIndex"
    default_score = 0

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=0,
            reason="Removing index is safe (doesn't block reads/writes)",
            details={"model": op.model_name if hasattr(op, "model_name") else "unknown"},
        )


class RemoveConstraintAnalyzer(OperationAnalyzer):
    """A constraint drop is a catalog change and scans nothing, like DropColumnConstraints.

    A check constraint scores with that helper. Code on the old release can still rely on a unique
    constraint while the deploy rolls out, for example an upsert whose ON CONFLICT needs the
    unique index, so a unique constraint, or one the analyzer cannot resolve, needs review.
    """

    operation_type = "RemoveConstraint"
    default_score = 2

    def analyze(self, op, migration=None) -> OperationRisk:
        constraint = self._removed_constraint(op, migration)
        details = {"model": op.model_name, "constraint": op.name}
        guidance = "Code still on the old release may rely on the constraint, for example an upsert whose ON CONFLICT needs the unique index. Remove that reliance one deploy before the constraint."
        if isinstance(constraint, models.CheckConstraint):
            return OperationRisk(
                type=self.operation_type,
                score=1,
                reason="Removing a check constraint is a catalog change (brief lock, no table scan)",
                details=details,
                guidance=guidance,
            )

        return OperationRisk(
            type=self.operation_type,
            score=2,
            reason="Removing a unique or unresolved constraint can break old-release code that relies on it during the deploy",
            details=details,
            guidance=guidance,
        )

    def _removed_constraint(self, op, migration) -> Optional[models.BaseConstraint]:
        state = self._state_before_operation(op, migration)
        if state is None:
            return None
        model_state = state.models.get((migration.app_label, op.model_name_lower))
        if model_state is None:
            return None
        return next(
            (constraint for constraint in model_state.options.get("constraints", []) if constraint.name == op.name),
            None,
        )


class RenameIndexAnalyzer(OperationAnalyzer):
    operation_type = "RenameIndex"
    default_score = 0

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=0,
            reason="Renaming an index is metadata-only (no rebuild, no scan)",
            details={"model": op.model_name, "old": op.old_name, "new": op.new_name},
        )


class RemoveIndexConcurrentlyAnalyzer(OperationAnalyzer):
    """Analyzer for RemoveIndexConcurrently.

    Non-blocking, but NOT idempotent: emits a bare DROP INDEX CONCURRENTLY with
    no IF EXISTS. After a partial failure the retry loop fails with "index does
    not exist". ConcurrentIndexIdempotencyPolicy blocks this; the score here
    keeps the per-operation report consistent.
    """

    operation_type = "RemoveIndexConcurrently"
    default_score = 2

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=2,
            reason="RemoveIndexConcurrently is non-idempotent (bare DROP INDEX CONCURRENTLY, no IF EXISTS)",
            details={"model": op.model_name if hasattr(op, "model_name") else "unknown"},
            guidance=f"""Don't use RemoveIndexConcurrently. It emits DROP INDEX CONCURRENTLY with no IF EXISTS, so after a partial failure every bin/migrate retry fails with "index does not exist".

Use RunSQL wrapped in SeparateDatabaseAndState:

    migrations.SeparateDatabaseAndState(
        state_operations=[migrations.RemoveIndex(...)],
        database_operations=[migrations.RunSQL(
            sql="DROP INDEX CONCURRENTLY IF EXISTS my_idx;",
            reverse_sql="SET lock_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS my_idx ON my_table (col);",
        )],
    )

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#adding-indexes)""",
        )


class _SafeConcurrentIndexAnalyzer(OperationAnalyzer):
    """Base for the PostHog concurrent-index helpers.

    All of them (the raw-SQL CreateIndexConcurrently / DropIndexConcurrently and
    the state-aware SafeAddIndexConcurrently / SafeRemoveIndexConcurrently /
    DropFieldIndexesConcurrently)
    encode the guarantees ConcurrentIndexIdempotencyPolicy enforces - timeout
    disabling, invalid-leftover recovery, and skip-if-already-applied - so they
    are safe by construction. Scoring them SAFE (vs the default "unknown
    operation" needs-review fallback) keeps the per-operation report honest
    about the recommended path.
    """

    default_score = 1
    safe_reason = "PostHog concurrent-index helper: idempotent (timeout disabling + invalid-leftover recovery)"

    @staticmethod
    def _index_name(op) -> str | None:
        index = getattr(op, "index", None)
        return getattr(index, "name", None) or getattr(op, "index_name", None) or getattr(op, "name", None)

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=self.default_score,
            reason=self.safe_reason,
            details={"model": getattr(op, "model_name", None), "index": self._index_name(op)},
        )


class CreateIndexConcurrentlyAnalyzer(_SafeConcurrentIndexAnalyzer):
    operation_type = "CreateIndexConcurrently"


class DropIndexConcurrentlyAnalyzer(_SafeConcurrentIndexAnalyzer):
    operation_type = "DropIndexConcurrently"


class DropFieldIndexesConcurrentlyAnalyzer(_SafeConcurrentIndexAnalyzer):
    operation_type = "DropFieldIndexesConcurrently"

    def analyze(self, op) -> OperationRisk:
        # The op takes a field, and derives the index names from it only when the migration applies.
        return OperationRisk(
            type=self.operation_type,
            score=self.default_score,
            reason=self.safe_reason,
            details={"model": op.model_name, "field": op.name},
        )


class SafeAddIndexConcurrentlyAnalyzer(_SafeConcurrentIndexAnalyzer):
    operation_type = "SafeAddIndexConcurrently"


class SafeRemoveIndexConcurrentlyAnalyzer(_SafeConcurrentIndexAnalyzer):
    operation_type = "SafeRemoveIndexConcurrently"


class DropForeignKeyAnalyzer(OperationAnalyzer):
    """The constraint drop that rides along with a state-only removal of a column or table.

    Dropping a foreign key is a catalog change and scans nothing, so it scores with `ADD
    CONSTRAINT ... NOT VALID` rather than with the operations that rewrite a table. Its locks
    are the risk, and the op takes them in a bounded, parent-first phase of its own. What the
    op cannot control is the rest of its transaction, so LockPhaseTransactionPolicy
    checks that at migration level.
    """

    operation_type = "DropForeignKey"
    default_score = 1

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=1,
            reason="DROP CONSTRAINT on a foreign key is a catalog change (parent-first bounded lock phase, no table scan)",
            details={
                "table": getattr(op, "table", None),
                "columns": getattr(op, "columns", None),
                "to_table": getattr(op, "to_table", None),
            },
            guidance=f"""Required beside a state-only removal of the column or table this foreign key sits on. Django stops cascading into a relation it cannot see, and the deferred constraint then fails the parent delete at COMMIT.

The transaction holds the parent locks until COMMIT. Keep this op alone in its migration, next to state-only operations at most, and pass every key on the table to one op with `column=[...]`.

Irreversible. Add the constraint back with `AddForeignKeyNotValid` in a new migration rather than by unapplying this one.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-columns)""",
        )


class DropColumnConstraintsAnalyzer(OperationAnalyzer):
    """The check and unique rules that go with a retiring column.

    Every drop is a catalog change on one table, taken under one bounded lock phase, so it
    scores with DropForeignKey. LockPhaseTransactionPolicy checks the rest of the transaction.
    """

    operation_type = "DropColumnConstraints"
    default_score = 1

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=1,
            reason="DROP CONSTRAINT and DROP INDEX for retiring columns are catalog changes (bounded lock phase, no table scan)",
            details={"table": getattr(op, "table", None), "columns": getattr(op, "columns", None)},
            guidance=f"""Finds every check and unique rule on the columns in the catalog, so it also drops rules no migration file names any more. Run it before the release that stops writing the columns, because a check that requires them then rejects every insert.

The transaction holds the table lock until COMMIT. Keep this op alone in its migration, next to state-only operations at most.

Irreversible. Add a rule back in a new migration rather than by unapplying this one.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-columns)""",
        )


class AddConstraintNotValidAnalyzer(OperationAnalyzer):
    """Phase 1 of the NOT VALID pattern - mirrors the score the RunSQL analyzer
    gives a hand-written `ADD CONSTRAINT ... NOT VALID` (safe: brief lock, no
    table scan). Follow up with ValidateConstraint.
    """

    operation_type = "AddConstraintNotValid"
    default_score = 1

    def analyze(self, op) -> OperationRisk:
        constraint = getattr(op, "constraint", None)
        return OperationRisk(
            type=self.operation_type,
            score=1,
            reason="ADD CONSTRAINT ... NOT VALID is safe (validates new rows only, no table scan)",
            details={"model": getattr(op, "model_name", None), "constraint": getattr(constraint, "name", None)},
            guidance="Follow up with ValidateConstraint in a later migration to check existing rows.",
        )


class ValidateConstraintAnalyzer(OperationAnalyzer):
    """Phase 2 of the NOT VALID pattern - mirrors the score the RunSQL analyzer
    gives a hand-written `VALIDATE CONSTRAINT` (slow on large tables but
    non-blocking: SHARE UPDATE EXCLUSIVE allows reads and writes).
    """

    operation_type = "ValidateConstraint"
    default_score = 2

    def analyze(self, op) -> OperationRisk:
        return OperationRisk(
            type=self.operation_type,
            score=2,
            reason="VALIDATE CONSTRAINT can be slow but non-blocking (allows reads/writes)",
            details={"model": getattr(op, "model_name", None), "constraint": getattr(op, "name", None)},
            guidance="Long-running on large tables but uses SHARE UPDATE EXCLUSIVE lock (allows normal operations).",
        )


class SeparateDatabaseAndStateAnalyzer(OperationAnalyzer):
    operation_type = "SeparateDatabaseAndState"
    default_score = 0

    def analyze(self, op, analyzer=None) -> OperationRisk:
        """
        Analyze SeparateDatabaseAndState operation.

        Note: The actual risk comes from database_operations inside this wrapper.
        The RiskAnalyzer will recursively analyze those operations separately.
        """
        if not hasattr(op, "database_operations") or not op.database_operations:
            return OperationRisk(
                type=self.operation_type,
                score=0,
                reason="Only state operations (no database changes)",
                details={},
            )

        db_op_types = [db_op.__class__.__name__ for db_op in op.database_operations]

        return OperationRisk(
            type=self.operation_type,
            score=0,
            reason=f"Wrapper operation - see nested operations for risk: {', '.join(db_op_types)}",
            details={"database_operations": ", ".join(db_op_types)},
        )


class SafeDropTableAnalyzer(OperationAnalyzer):
    """The drop-table helper that takes its locks up front (posthog/migration_helpers/safe_drop_table.py).

    Scores with the staged `DROP TABLE IF EXISTS` the RunSQL analyzer already recognizes,
    because it is the same drop. What it adds is lock ordering, so a live read is never
    the deadlock victim, not a weaker guarantee about the rows.
    """

    operation_type = "SafeDropTable"

    def analyze(self, op, migration=None, loader=None) -> OperationRisk:
        tables = [table.lower() for table in op.tables]
        staged = (
            migration
            and loader
            and all(check_drop_properly_staged("table", table, migration, loader) for table in tables)
        )
        if staged:
            return OperationRisk(
                type=self.operation_type,
                score=2,
                reason="SafeDropTable - properly staged (prior state removal found)",
                details={"tables": tables},
                guidance=f"""✅ **Validated staged drop:** Found prior SeparateDatabaseAndState that removed each model from state.

Remaining checklist is the one for any staged drop: all code references removed, one full deployment cycle waited since the state removal, and no other table referencing these.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-tables)""",
            )

        return OperationRisk(
            type=self.operation_type,
            score=5,
            reason="SafeDropTable - no prior state removal found",
            details={"tables": tables},
            guidance=f"""❌ **Missing state removal:** Could not find prior SeparateDatabaseAndState that removed this model.

SafeDropTable handles the lock order, not the staging. The model still has to leave Django state a full deployment cycle earlier, with a DropForeignKey for each key into a hot parent.

[See the migration safety guide]({SAFE_MIGRATIONS_DOCS_URL}#dropping-tables)""",
        )
