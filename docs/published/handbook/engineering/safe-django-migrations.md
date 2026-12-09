---
title: Safe Django Migrations
showTitle: true
noindex: true
---

This guide explains how to safely perform dangerous Django migration operations in production with PostgreSQL. Each section covers a risky operation and provides step-by-step instructions for the safe approach.

> **Rule of thumb:** Never run a migration that drops, renames, or removes anything while any running code could still reference it. Use a two-phase approach: remove references → wait → drop.

**Context:** These guidelines are written for zero-downtime, rolling-deploy environments like PostHog's production setup. In single-instance or development setups, you can take shortcuts at your own risk — but these patterns prevent downtime in production.

## Table of Contents

- [Altering Hot Tables](#altering-hot-tables)
- [Dropping Tables](#dropping-tables)
- [Dropping Columns](#dropping-columns)
- [Renaming Tables](#renaming-tables)
- [Renaming Columns](#renaming-columns)
- [Adding NOT NULL Columns](#adding-not-null-columns)
- [Adding Indexes](#adding-indexes)
- [Adding Constraints](#adding-constraints)
- [Running Data Migrations](#running-data-migrations)
- [Using SeparateDatabaseAndState](#using-separatedatabaseandstate)
- [Changing Choices and Help Text](#changing-choices-and-help-text)
- [General Best Practices](#general-best-practices)

## Altering Hot Tables

**Problem:** `posthog_team`, `posthog_user`, `posthog_organization`, and `posthog_project` are read on virtually every request. Every `ALTER TABLE` — including the "safe" patterns elsewhere in this guide, like adding a nullable column — needs an `ACCESS EXCLUSIVE` lock. The danger is not the ALTER itself (a nullable `ADD COLUMN` is metadata-only and takes milliseconds once it runs); it's the **lock queue**: while the ALTER waits behind in-flight queries, Postgres queues every later query on the table behind it. On a hot table that means site-wide request pile-ups and 5xx errors until `lock_timeout` cancels the ALTER — and since `bin/migrate` retries with exponential backoff, the stall repeats in waves until the ALTER finally wins the race.

This is not theoretical: a plain nullable `AddField` on `Team` — exactly what this guide's NOT NULL section recommends as the safe pattern — has caused roughly an hour of recurring 5xx waves in production while it lost the lock race retry after retry.

### Safe Approach: Don't Alter the Table

For `Team`, most new fields shouldn't be on the table at all. Domain-specific fields belong on a **Team extension model** (see `posthog/models/team/README.md`) — that's a `CREATE TABLE`, which takes no lock on `posthog_team` whatsoever.

`CREATE INDEX CONCURRENTLY` (via `SafeAddIndexConcurrently`, see [Adding Indexes](#adding-indexes)) is also fine: it only takes `SHARE UPDATE EXCLUSIVE`, which doesn't block reads or writes.

### If You Genuinely Must Alter a Hot Table

The migration analyzer (`HotTableAlterPolicy`) blocks any DDL on these tables in CI. To accept the risk:

1. Confirm the field really is core (team identity, cross-product settings, SDK config) and not a candidate for an extension model.
2. Add `<app_label>.<migration_name>` to `posthog/management/migration_analysis/hot_table_acknowledged_migrations.txt` and obtain independent DevEx approval. The acknowledgment accepts the risk; it does not make the migration safe.
3. Coordinate the deploy with #team-infrastructure for a low-traffic window.

Changes to the hot-table acknowledgment list, `atomic_false_acknowledged_migrations.txt`, and `.github/scripts/migration-deletion-allowlist.txt` require DevEx code-owner approval before merge.
This review gate does not enforce deployment timing; coordinate the window separately.

The acknowledgment removes the block, but the analyzer still reports the migration as Needs Review, not Safe, because the lock queue risk is unchanged.

### Foreign Keys to Hot Tables

**Problem:** The hazard above also fires from the _referencing_ side, and from **any** app — a plain `CreateModel` or `AddField` in a product app with a `ForeignKey(to="posthog.team", ...)` (or `to=settings.AUTH_USER_MODEL`, which resolves to `posthog_user`). Creating the FK constraint takes a `SHARE ROW EXCLUSIVE` lock on the _referenced parent_ table, even though the child table is brand new. That lock conflicts with the `ROW EXCLUSIVE` lock every `INSERT`/`UPDATE`/`DELETE` on the parent holds, so under write traffic the lock request queues behind in-flight writes, `lock_timeout` cancels it, and each `bin/migrate` retry repeats the stall. A `CreateModel` with an FK to `posthog_team` has blocked a deploy this way.

`HotTableAlterPolicy` flags `CreateModel` / `AddField` whose FK target resolves to a hot table (it skips FKs declared `db_constraint=False`). Two options:

**Option A — `db_constraint=False` (the only truly lock-free path):**

```python
# CreateModel / AddField then emit no FK constraint and take NO lock on the parent.
# Referential integrity is enforced in application code only.
team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False)
```

This is the option that avoids the parent lock entirely — reach for it when you can live without database-level enforcement.

**Option B — a real DB constraint, two-phase via the helper:**

Declare the FK `db_constraint=False` (so `CreateModel` / `AddField` take no lock), then add the constraint back in a later migration with `AddForeignKeyNotValid`, and `ValidateForeignKey` after that:

```python
# 00xx_add_fk_not_valid.py  (brief SHARE ROW EXCLUSIVE on the parent — see caveat below)
from posthog.migration_helpers import AddForeignKeyNotValid

operations = [
    AddForeignKeyNotValid(
        model_name="mymodel",
        name="mymodel_team_id_fk",
        column="team_id",
        to_table="posthog_team",
        to_column="id",
    ),
]

# 00yy_validate_fk.py  (SHARE UPDATE EXCLUSIVE on the child, no parent lock)
from posthog.migration_helpers import ValidateForeignKey

operations = [
    ValidateForeignKey(model_name="mymodel", name="mymodel_team_id_fk"),
]
```

Be honest about the lock: `ADD CONSTRAINT ... NOT VALID` still takes a **brief** `SHARE ROW EXCLUSIVE` lock on the parent for the catalog metadata add. It skips the row-validation scan, so it shrinks the lock window to metadata-only — but it does **not** eliminate the parent lock. Only `db_constraint=False` (Option A) is truly lock-free. The follow-up `VALIDATE CONSTRAINT` scans child rows under `SHARE UPDATE EXCLUSIVE` and takes no lock on the parent.

If the FK genuinely must lock the hot table on add, acknowledge it the same way as any other hot-table DDL (add the migration to `hot_table_acknowledged_migrations.txt` and coordinate the deploy).

## Dropping Tables

**Problem:** `DeleteModel` operations drop tables immediately. This breaks backwards compatibility during deployment and **cannot be rolled back** - once data is deleted, any rollback deployment will fail because the table no longer exists.

### Why This Is Dangerous

- **No rollback:** If deployment fails and you need to roll back, the table and all its data are already gone
- **Breaks running code:** Old application servers still reference the table during deployment
- **Data loss is permanent:** Accidentally dropped data cannot be recovered (unless from backups)

### Safe Approach

Deploy table drops in separate phases with safety delays:

**Step 1: Remove model and all references (single PR)**

In one PR, remove the model and all code that references it:

1. Remove all application code that uses the model:
   - Delete imports of the model
   - Remove API endpoints, views, serializers
   - Remove business logic that queries or writes to it
   - Remove references in background jobs, async workers (Celery, plugins), cron tasks

2. Delete the model class from `models.py`

3. Run `makemigrations` - Django will generate a `DeleteModel` operation

4. Wrap the generated migration in `SeparateDatabaseAndState` to only affect Django's state, not the database:

```python
from posthog.migration_helpers import DropForeignKey


class Migration(migrations.Migration):
    dependencies = []

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name='OldFeature'),
            ],
            database_operations=[
                # Required when the table has an FK to a hot parent (Team, User, Organization,
                # Project). Django stops cascading into a table it cannot see, so the child rows
                # outlive a parent delete. The constraint is DEFERRABLE INITIALLY DEFERRED, so the
                # parent delete completes its cascade and then fails at COMMIT.
                DropForeignKey("posthog_oldfeature", to_table="posthog_team"),
            ],
        ),
    ]
```

5. Deploy this PR and verify no errors in production

**Deleting a parent becomes impossible if you skip that constraint drop.** Once the model leaves Django's state, a `Team.objects.delete()` cascade no longer reaches the table, so its rows keep referencing the team. Because the constraint is deferred, Postgres raises the violation at `COMMIT`, after the whole cascade has run, and the delete can never succeed. Team and organization deletion stay broken for every tenant with rows in that table until someone drops it. Run `python manage.py audit_orphan_hot_table_fks` against a long-lived database to list tables already in this state; a squashed history leaves no trace of them in the migration files.

**Test infrastructure note:** If your table has foreign keys pointing TO frequently-truncated tables like `User`, `Team`, or `Organization`, you may see test failures like `cannot truncate a table referenced in a foreign key constraint`. This happens because:

- Django's `TransactionTestCase` uses `TRUNCATE` to clean up between tests
- PostgreSQL won't truncate a table that has FKs pointing to it
- Since the model is removed from Django's state, Django doesn't know to include it in the truncate list
- Fix: Drop the FK constraints in `database_operations` (see the example above) - required anyway, because leaving them breaks parent deletion

**Step 2: Wait for safety window**

- Wait at least one full deployment cycle
- This ensures no rollback or hotfix can reintroduce code that expects the table
- Allows all application servers, workers, and background jobs to roll over

**Step 3: Drop the table (optional)**

- Safe to leave unused tables temporarily, but long-term they can clutter schema introspection and slow migrations
- Ensure no other models reference this table via foreign keys before dropping (Django won't cascade automatically)
- Drop it with `SafeDropTable` from `posthog.migration_helpers`, not with a hand-written `RunSQL`. See [the lock order hazard](#drop-table-lock-order) below for what it protects against
- In the PR description, reference the model removal PR (e.g., "Model removed in #12345, deployed X days ago") so reviewers can verify the safety window

### DROP TABLE lock order

`DROP TABLE` takes `ACCESS EXCLUSIVE` on the dropped table and on every table its own foreign keys reference, one relation at a time while the statement runs. `ALTER TABLE ... DROP CONSTRAINT` on a foreign key does the same: the child first, then the parent. An application query takes `AccessShare` on the tables it reads, also one at a time, and a query that joins a parent to the child locks the parent first. When the child holds keys into `posthog_team`, `posthog_organization`, `posthog_user` or any other busy table, the two orders cross and the two sessions form a real deadlock cycle.

A short `lock_timeout` does not break the cycle, because a cycle is resolved by the deadlock detector rather than by the lock timeout. Each waiting backend runs the detector after it has waited for `deadlock_timeout`, and the backend that finds the cycle aborts itself. When the application query entered the wait first, Postgres kills the read and the user sees a 500 on a screen unrelated to the deploy. When the migration entered first, Postgres kills the migration on every `bin/migrate` retry and the deploy stays blocked.

`SafeDropTable` and `DropForeignKey` take the locks from the migration side first. Each reads the referenced parents out of `pg_constraint`, takes `ACCESS EXCLUSIVE` on every parent and then the child in a single `LOCK TABLE`, and only then runs the drop, so the drop needs no new lock. The lock phase runs under a `lock_timeout` and a `statement_timeout` of half the server's `deadlock_timeout`, capped at one second, so the migration abandons its own wait before its own detector runs and `bin/migrate` retries it. That biases a cycle toward the migration. It does not settle every cycle: each backend arms its detector when its own wait starts, so a query that began to wait more than the budget earlier reaches its detector first.

The transaction holds those locks until `COMMIT`. A second drop in the same transaction then waits for new parents while the first drop's parents stay locked, which rebuilds the crossed order. Keep a `DropForeignKey` or `SafeDropTable` alone in its migration, next to state-only operations at most, and give it every key or table of the retirement at once. The migration risk analyzer blocks a migration that does otherwise.

```python
from posthog.migration_helpers import SafeDropTable


class Migration(migrations.Migration):
    operations = [
        SafeDropTable(["posthog_oldfeature", "posthog_oldfeaturerun"]),
    ]
```

Pass every table of one retirement to a single operation. They are locked and dropped together, so a key between two of them needs no ordering at the call site. The operation is idempotent, so a `bin/migrate` retry is free, and it tracks no Django state, so step 1 above is still required.

Never `SET lock_timeout = 0` on a drop that reaches a hot parent. Migrations already run under `MIGRATE_LOCK_TIMEOUT` (`posthog/settings/data_stores.py`), which is 20 seconds by default, and that is long enough that a raw drop still queues a 20-second `ACCESS EXCLUSIVE` request with every later query behind it.

**Important notes:**

- Drop operations are irreversible - once data is deleted, it's gone and any rollback will fail without the table
- A retry after a lost lock race runs the drop again, because the lock phase failed before the drop. `DROP TABLE IF EXISTS` makes a retry a no-op only after the drop completed
- A partitioned table, or a table in an inheritance hierarchy, is refused with an error rather than dropped. The lock list covers the named tables and their foreign-key parents, and the members of the hierarchy never enter it. Retire one of those with a migration that locks the hierarchy itself

### Example

```python
# ❌ DANGEROUS - Never do this
class Migration(migrations.Migration):
    operations = [
        migrations.DeleteModel(name='OldFeature'),
    ]

# ✅ SAFE - Multi-phase approach with SeparateDatabaseAndState
# Step 1: Remove model and all references (deploy this in one PR)
#   - Delete all code that imports/uses OldFeature
#   - Delete OldFeature class from models.py
#   - Run makemigrations and wrap in SeparateDatabaseAndState
class Migration(migrations.Migration):
    dependencies = []

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name='OldFeature'),
            ],
            database_operations=[
                # Drop FK constraints if table references User/Team/Organization
                # to avoid blocking TransactionTestCase TRUNCATE operations
            ],
        ),
    ]

# Step 2: Much later (weeks), optionally drop the table
class Migration(migrations.Migration):
    dependencies = []

    operations = [
        SafeDropTable("posthog_oldfeature"),
    ]
```

### Removing a whole product or app

Removing a product (`products/<name>/`) is the phased table drop above — once per model — plus app teardown. It is **not** a folder delete.

**Do not "remove" a table by deleting its migration file.** The deleted-migration check in the `repo-checks` CI job (the `hogli lint:migration-deletions` command) blocks deleting any migration that exists on master; genuinely intentional, reviewed deletions (a product move, a revert, a squash) are acknowledged in `.github/scripts/migration-deletion-allowlist.txt`. Deleting the file drops nothing:

- The table and its FK constraints stay in every database where the migration already ran.
- The `django_migrations` rows linger as orphans — harmless (Django ignores migrations for apps not in `INSTALLED_APPS`) but never cleaned up.
- Fresh databases never create the table, so production and CI diverge.
- The migration risk analyzer rebuilds master's schema, then checks out each open PR's tree, so any in-flight branch that predates the deletion still carries the file and gets it re-analyzed as a brand-new migration — a phantom "blocked" flag that only clears once that branch merges master.

Safe order:

1. Strip all usage and the model classes, and drop the tables via the [phased approach](#dropping-tables) (state-only `DeleteModel`, wait a deploy cycle, then `SafeDropTable`). Keep the app in `INSTALLED_APPS` so its migrations still run.
   Once the models are out of Django's state, the next migration squash writes an empty initial migration for the app, and no new squash file depends on it.
   Note: other apps' migrations depend on this app's migration files, not on its models, so the model classes do not need to stay for them.
2. Remove the app from `INSTALLED_APPS` and delete the `products/<name>/` folder only after the drop migration has deployed everywhere and no migration file outside the app names one of its migrations as a dependency.
   Django resolves a dependency by app label and migration name, and loads migrations only from installed apps.
   Each squash writes `schema_addons` files that depend on every app that still had models at that squash. Those references go away only when that squash's files are deleted.
3. Optionally `DELETE FROM django_migrations WHERE app = '<app_label>'` to clear the orphan rows.

Leaving the table in place — code and model classes gone, table dropped in a follow-up — is a legitimate shortcut for a small retired product: it dodges the rolling-deploy window where in-flight requests hit a dropped table. Just make the leftover table a tracked follow-up, not an accident.

## Dropping Columns

**Problem:** `RemoveField` operations drop columns immediately. This breaks backwards compatibility during deployment and **cannot be rolled back** - once data is deleted, any rollback deployment will fail because the column no longer exists.

### Safe Approach: Retire the field, keep the column

**Strongly recommended:** don't drop the column. Take the field out of the ORM and stop there. An unused column costs almost nothing, keeps its data, and needs no deploy coordination.

Deleting the field and running `makemigrations` is **not** a way to do that. Django names every concrete field in every `SELECT` and `INSERT` it writes, whether or not any code reads it:

```text
SELECT "posthog_mymodel"."id", "posthog_mymodel"."name", "posthog_mymodel"."myfield" FROM ...
```

So `makemigrations` writes a plain `RemoveField`, which drops the column in the same deploy that stops the code asking for it. Marking the field deprecated in a comment does not help either, because the field is still on the model and the ORM still names it.

Two supported ways to actually take the field out of the ORM:

**`deprecate_field()` - keep the field on the model, write no migration.**

```python
from posthog.migration_helpers import deprecate_field

class MyModel(models.Model):
    myfield = deprecate_field(models.BooleanField(null=True, blank=True))
```

Reads and writes log a `DeprecationWarning` and the column leaves every query. Under `makemigrations` and `migrate` the real field comes back, so Django's migration state and the schema stay as they are. Pass `raise_on_access=True` to turn the warning into an error once you believe no caller is left.

The field must already be `null=True`, and the helper refuses it otherwise. Nothing writes the column once the field is hidden, so a `NOT NULL` column would reject every later insert. Make the field nullable in its own migration first, where a reviewer can see the `DROP NOT NULL` it takes.

**`untrack_field()` - take the field off the model now, in a state-only migration.**

```python
from posthog.migration_helpers import untrack_field

operations = [untrack_field("mymodel", "myfield")]
```

Delete the field from the model, run `makemigrations`, then replace the generated `RemoveField` operations with this. The column stays in Postgres.

The field must already be `null=True` here too, and this helper cannot refuse it the way `deprecate_field()` does, because it takes field names rather than fields. Django stops naming the column in `INSERT`s as soon as the field leaves state, so a `NOT NULL` column with no database default rejects every insert the next release writes. Foreign key columns are usually `NOT NULL`, so check before you untrack one.

Pick `deprecate_field()` when you want no migration and don't mind a dead line on the model. Pick `untrack_field()` when you want the model clean and don't mind a migration file.

**If the column has a foreign key, dropping the constraint in the same migration is required, not optional.** Once the field leaves Django's state, a parent delete stops cascading into it, so the child rows outlive the parent. Django's foreign keys are `DEFERRABLE INITIALLY DEFERRED`, so Postgres checks at `COMMIT`, after the whole cascade has run, and raises. The delete can never succeed. This is the same failure that [Dropping Tables](#dropping-tables) describes, reached through a column instead of a table.

```python
from posthog.migration_helpers import DropForeignKey, untrack_field

operations = [
    untrack_field(
        "mymodel",
        "owner",
        database_operations=[DropForeignKey("posthog_mymodel", column="owner_id")],
    ),
]
```

`DropForeignKey` reads the constraint name out of `pg_constraint`, so there is nothing to hardcode. Never hand-write `ALTER TABLE ... DROP CONSTRAINT IF EXISTS <name>`: Django names foreign keys with a hash suffix, and `IF EXISTS` turns a wrong guess into a migration that succeeds and drops nothing. The drop is a catalog change, but it locks the child and the parent until `COMMIT`, so it takes its locks parent first in a bounded phase of its own. See [the lock order hazard](#drop-table-lock-order).

Several keys on one table go in one operation, `DropForeignKey("posthog_mymodel", column=["owner_id", "team_id"])`, so they share one lock phase. Keep that operation alone in its migration, next to the state-only `untrack_field` at most. Keys on other tables, and any other schema change to the same table, go in migrations of their own. The migration risk analyzer blocks a migration that runs two `DropForeignKey` operations, or one beside other database operations.

When the keys point at several busy parents, one lock phase has to win every parent at once, which can fail on every retry under load. Set `atomic = False` on the migration instead and give each key its own `DropForeignKey`. Each one then locks one parent and the child in a transaction of its own, and a retry skips the keys already dropped. List the migration in `atomic_false_acknowledged_migrations.txt`, because `AtomicFalsePolicy` asks for that. The migration risk analyzer blocks one `DropForeignKey` whose keys reach two or more of `posthog_team`, `posthog_user`, `posthog_organization` and `posthog_project`, with or without `atomic = False`.

**`deprecate_field()` is not an option for a foreign key.** It writes no migration, so there is nowhere for the constraint drop to live, and the hidden column leaves exactly the orphan described above. Use `untrack_field()` with `DropForeignKey`.

**Check and unique rules on the column go before the release that stops writing it.** A check that requires the column rejects every insert once nothing fills it, and a unique rule over it guards nothing. Drop them with `DropColumnConstraints`, in a migration before the one that untracks the field:

```python
from posthog.migration_helpers import DropColumnConstraints

migrations.SeparateDatabaseAndState(
    state_operations=[
        migrations.AlterUniqueTogether(name="mymodel", unique_together=set()),
        migrations.RemoveConstraint(model_name="mymodel", name="one_owner_set"),
    ],
    database_operations=[DropColumnConstraints("posthog_mymodel", columns=["owner_id"])],
)
```

It finds every check, unique and exclusion constraint and every unique index that covers the columns in the catalog, and drops them under one bounded lock on the table. Do not hand-write `DROP CONSTRAINT IF EXISTS <name>` or `DROP INDEX IF EXISTS <name>` for this. Django names a `unique_together` constraint with a hash suffix, and a long-lived database can hold unique indexes that earlier constraint swaps left behind and no migration file names any more. A typed name finds neither, and `IF EXISTS` hides the miss. The migration risk analyzer blocks a forward drop of a name with Django's hash suffix. Keep this operation alone in its migration too.

### If you must drop the column

Only after one of the above has been deployed for at least one full deploy cycle. That deployed release is what makes the drop safe: no running pod names the column any more, so nothing fails while the rollout finishes.

Both paths finish the same way. The column leaves Django's state through `untrack_field()`, then a following migration drops it with `RunSQL`:

```python
operations = [
    migrations.RunSQL(
        sql='ALTER TABLE "posthog_mymodel" DROP COLUMN IF EXISTS "myfield";',
        reverse_sql='ALTER TABLE "posthog_mymodel" ADD COLUMN IF NOT EXISTS "myfield" varchar(32) NULL;',
    ),
]
```

Coming from `deprecate_field()`, delete the wrapped line, run `makemigrations`, and replace the generated `RemoveField` with `untrack_field()` as above. Both migrations can go in one PR, because the analyzer follows migration dependencies and an ancestor in the same PR counts. Coming from `untrack_field()`, the state removal is already deployed, so only the `RunSQL` is left.

Never let `makemigrations` write the drop for you as a plain `RemoveField`. That operation removes the field from state and drops the column together, which is indistinguishable from dropping a column nobody staged, and the analyzer blocks it for that reason.

**Important notes:**

- Dropping a column is irreversible - the data is permanently deleted. `reverse_sql` can re-add an empty column so the migration unapplies, but it cannot restore the values
- `DROP COLUMN` takes an `ACCESS EXCLUSIVE` lock (briefly) - on a [hot table](#altering-hot-tables) schedule it for a low-traffic window
- Check for readers outside Django before dropping. `nodejs/`, `rust/`, Temporal workers, and Metabase queries do not go through the ORM, so hiding the field from Django tells you nothing about them
- The "Migration Risk Analysis" CI job scores a bare `RemoveField` at 5, its highest risk. A `RunSQL` drop or `SafeDropTable` scores 2 (Needs Review) once the analyzer finds the state removal in an ancestor migration, which it checks on its own with no allowlist to maintain. It never scores Safe, because the analyzer can't tell whether the state removal has deployed yet, so a person always reviews it. Only a state removal in the same app counts, and not one that a later migration reverses by adding the field or model back

## Renaming Tables

**Problem:** `RenameModel` operations rename tables immediately. This breaks old code that still references the old table name during deployment.

### Safe Approach: Don't Rename

**Strongly recommended:** Accept the original table name even if it's wrong. Renaming tables in production creates significant complexity and risk for minimal benefit. The table name is an implementation detail that users never see.

## Renaming Columns

**Problem:** `RenameField` operations rename columns immediately. This breaks old code that still references the old column name during deployment.

### Safe Approach: Use db_column

**Strongly recommended:** Don't rename columns in production. Accept the original name and use Django's `db_column` parameter to map a better Python name to the existing database column:

```python
class MyModel(models.Model):
    better_name = models.CharField(db_column='old_bad_name', max_length=100)
```

This gives you a clean Python API without the risk of renaming the database column.

## Adding NOT NULL Columns

**Problem:** Adding a `NOT NULL` column without a default requires rewriting the entire table. This locks the table and can cause deployment timeouts.

A Python `default=` does not rewrite the table, even a callable one. Django calls the callable once, adds the column with that value as a constant `DEFAULT`, and then drops the default. Postgres 11 and later store a constant default without touching the rows. The cost is that every existing row gets the same value: one `uuid4()`, or the time the migration ran for `timezone.now`. With `unique=True` the migration fails on any table with two or more rows. The dropped default also breaks inserts during the deploy: pods still on the old release leave the new column out of their `INSERT`s, Postgres fills it with NULL, and the NOT NULL constraint rejects the row. A constant `db_default=` stays on the column and avoids this, so the migration risk analyzer scores only that form as safe. A `db_default=` that is a volatile database function such as `RandomUUID()` is different: Postgres evaluates it for each row and rewrites the table.

### Why This Is Dangerous

- **Table locks:** PostgreSQL must rewrite every row to add the value
- **Long operation time:** On large tables, this can take minutes or hours
- **Deployment timeout:** Migration might exceed timeout limits
- **Blocks all writes:** No data can be written to the table during the migration

### Safe Approach: Three-Phase Deployment

1. Add column as nullable
2. Backfill data
3. Add NOT NULL constraint

> **Note:** "safe" here means no table rewrite. On [hot tables](#altering-hot-tables) even a nullable `ADD COLUMN` can stall traffic while it waits for its lock.

**Step 1: Add column as nullable**

```python
class Migration(migrations.Migration):
    operations = [
        migrations.AddField(
            model_name='mymodel',
            name='new_field',
            field=models.CharField(max_length=100, null=True),  # Allow NULL
        ),
    ]
```

Deploy this change.

**Step 2: Backfill data for all rows**

For small/medium tables with static values, use simple UPDATE:

```python
class Migration(migrations.Migration):
    operations = [
        migrations.RunSQL(
            sql="UPDATE mymodel SET new_field = 'default_value' WHERE new_field IS NULL",
        ),
    ]
```

For large tables, use batching to avoid long locks:

```python
from django.db import migrations

def backfill_in_batches(apps, schema_editor):
    MyModel = apps.get_model('myapp', 'MyModel')
    batch_size = 10000

    while True:
        ids = list(
            MyModel.objects.filter(new_field__isnull=True)
            .values_list('id', flat=True)[:batch_size]
        )
        if not ids:
            break

        MyModel.objects.filter(id__in=ids).update(new_field='default_value')

class Migration(migrations.Migration):
    operations = [
        migrations.RunPython(backfill_in_batches),
    ]
```

**Step 3: Add NOT NULL constraint**

```python
class Migration(migrations.Migration):
    operations = [
        migrations.AlterField(
            model_name='mymodel',
            name='new_field',
            field=models.CharField(max_length=100, null=False),  # Now NOT NULL
        ),
    ]
```

Or use RunSQL for more control:

```python
class Migration(migrations.Migration):
    operations = [
        migrations.RunSQL(
            sql="ALTER TABLE mymodel ALTER COLUMN new_field SET NOT NULL",
            reverse_sql="ALTER TABLE mymodel ALTER COLUMN new_field DROP NOT NULL",
        ),
    ]
```

## Adding Indexes

**Problem:** Creating indexes without `CONCURRENTLY` locks the table for the entire duration of index creation. On large tables, this can take minutes or hours, blocking all writes.

### Why This Is Dangerous

- **Table locks:** Normal `CREATE INDEX` holds an exclusive lock
- **Long operation time:** Index creation on large tables can take hours
- **Blocks all writes:** No data can be written during index creation
- **Deployment timeout:** Migration might exceed timeout limits

### Why `AddIndexConcurrently` Is Not Enough

Do not use `AddIndexConcurrently` / `RemoveIndexConcurrently` directly.
They are non-blocking, but they are **not idempotent**:
Django emits a bare `CREATE INDEX CONCURRENTLY` (or `DROP INDEX CONCURRENTLY`)
with no `IF NOT EXISTS` / `IF EXISTS`, and there is no hook to disable
`lock_timeout` or `statement_timeout` for the build.

Deploy runs migrations under a `lock_timeout`, and `bin/migrate` re-runs the
**entire** migration on failure with exponential backoff.
`CREATE INDEX CONCURRENTLY` is non-transactional and runs with `atomic = False`,
so if the build is cancelled (a single transient `lock_timeout` while another
session holds a conflicting lock is enough; OOM, deploy timeout, statement_timeout,
SIGTERM and PG restarts can do the same) PostgreSQL leaves an **invalid** index
behind with nothing to roll it back.
The next retry then re-issues the same bare statement and fails with
`relation "..." already exists` (or `index "..." does not exist` for drops).
The migration is now stuck and blocks all deploys until someone drops or
`REINDEX`es the invalid index by hand.

`IF NOT EXISTS` alone is **not enough** either. PG's `IF NOT EXISTS` is
name-level, not state-level — it skips when an index with that name exists,
regardless of whether it is valid (`indisvalid = false`). A bare retry under
`IF NOT EXISTS` will silently no-op past an invalid leftover and mark the
migration applied while the index does nothing.

This is enforced: `ConcurrentIndexIdempotencyPolicy` in the migration risk
analyzer blocks any migration that uses `AddIndexConcurrently`,
`RemoveIndexConcurrently`, or a raw `RunSQL` concurrent index without
`IF [NOT] EXISTS`.

### Safe Approach: `SafeAddIndexConcurrently` Helper (Recommended)

**Adding an index? Use `SafeAddIndexConcurrently`.**
It takes a `model_name` + Django `Index` (like Django's `AddIndexConcurrently`), tracks state itself — no `SeparateDatabaseAndState`, no re-spelling the index as raw SQL — and adds the safety the bare Django op lacks: disables `lock_timeout`/`statement_timeout`, skips an already-valid index, and rebuilds an `indisvalid = false` leftover from an interrupted build.

```python
from django.db import migrations, models

from posthog.migration_helpers import SafeAddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False  # Required for CONCURRENTLY

    operations = [
        SafeAddIndexConcurrently(
            model_name="mymodel",
            index=models.Index(fields=["field_name"], name="mymodel_field_idx"),
        ),
    ]
```

Dropping an index uses the mirror helper, `SafeRemoveIndexConcurrently`
(`model_name` + index `name`).

Django also creates indexes outside `Meta.indexes`, so `SafeRemoveIndexConcurrently` cannot find them: the index of a field with `db_index=True`, including every `ForeignKey` by default, and the `_like` pattern-ops companion of a varchar or text field with `db_index=True` or `unique=True`.
Drop them with `DropFieldIndexesConcurrently(model_name="mymodel", name="team")`, which derives the names the way Django does, so no hash-suffixed name is typed by hand.

- For a field with `db_index=True`, set `db_index=False` on the model and use the op in place of the `AlterField` that `makemigrations` writes. It drops both indexes.
- For a field with `unique=True`, it drops only the `_like` companion. Model state cannot record that, so a fresh database still creates the companion.

It refuses when the table holds another index on only that column that no `Meta` index or constraint names. It also refuses when no other btree index leads with the column while a parent delete still reads it, including through a foreign key that only the database holds, such as one added with `AddForeignKeyNotValid`. A partial index counts only when its sole condition is `<column> IS NOT NULL`, because a key lookup never matches a null.

### Raw-SQL variant: `CreateIndexConcurrently` / `DropIndexConcurrently`

When the index doesn't map cleanly to a Django `Index` (e.g. an expression
the ORM can't model), use the raw-SQL helpers. They subclass `RunSQL`, which
doesn't touch Django state, so they must be wrapped in
`SeparateDatabaseAndState` with a matching `AddIndex` / `RemoveIndex`:

```python
from django.db import migrations, models

from posthog.migration_helpers import CreateIndexConcurrently


class Migration(migrations.Migration):
    atomic = False  # Required for CONCURRENTLY

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="mymodel",
                    index=models.Index(fields=["field_name"], name="mymodel_field_idx"),
                ),
            ],
            database_operations=[
                CreateIndexConcurrently(
                    index_name="mymodel_field_idx",
                    table_name="mymodel",
                    columns="(field_name)",
                ),
            ],
        ),
    ]
```

### Fallback: Raw `RunSQL` + `lock_timeout = 0` + `IF NOT EXISTS`

For exotic cases the helper doesn't cover (partitioned tables, custom
operator classes the helper hasn't grown a knob for yet, etc.), raw `RunSQL`
is still accepted by the policy as long as it includes `IF [NOT] EXISTS`:

```python
migrations.RunSQL(
    sql="""
        SET lock_timeout = 0;
        SET statement_timeout = 0;
        CREATE INDEX CONCURRENTLY IF NOT EXISTS mymodel_field_idx
        ON mymodel (field_name);
    """,
    reverse_sql="DROP INDEX CONCURRENTLY IF EXISTS mymodel_field_idx;",
)
```

This form is strictly weaker than the helper: it does not detect or clean up
an `indisvalid = false` leftover. If a prior deploy was interrupted by
anything other than `lock_timeout`, manual `REINDEX INDEX CONCURRENTLY` or
`DROP INDEX CONCURRENTLY IF EXISTS` is needed before re-running. Prefer the
helper.

### Key Points

- **Never use `AddIndexConcurrently` / `RemoveIndexConcurrently` directly** — they are non-idempotent and the CI policy blocks them
- **Prefer `SafeAddIndexConcurrently` / `SafeRemoveIndexConcurrently` from `posthog.migration_helpers`** — they take a `model_name` + Index, track Django state themselves (no `SeparateDatabaseAndState`), disable both timeouts, and recover from invalid leftover indexes
- Use the raw-SQL `CreateIndexConcurrently` / `DropIndexConcurrently` (wrapped in `SeparateDatabaseAndState`) only when the index doesn't map to a Django `Index`
- Drop the indexes Django creates for a field, such as a `ForeignKey` index or a `_like` companion, with `DropFieldIndexesConcurrently`, never with `DropIndexConcurrently` and a hand-typed name, which the CI policy blocks
- Raw `RunSQL` with `SET lock_timeout = 0; SET statement_timeout = 0; CREATE INDEX CONCURRENTLY IF NOT EXISTS ...` is acceptable as a last-resort fallback but does not recover from invalid leftovers
- Set `atomic = False` (required for all `CONCURRENTLY` operations)
- If a prior deploy already left an invalid index (the helper would catch this on next run, but the fallback won't), clean it up with `REINDEX INDEX CONCURRENTLY` or `DROP INDEX CONCURRENTLY IF EXISTS` before re-running

## Adding Constraints

**Problem:** Adding constraints like `CHECK` or `FOREIGN KEY` validates all existing rows, locking the table during validation.

### Why This Is Dangerous

- **Table locks:** Constraint validation scans the entire table
- **Long operation time:** Validation on large tables can take minutes
- **Blocks writes:** Table is locked during validation
- **Rollback risk:** If validation fails, migration fails

### Safe Approach: NOT VALID Pattern

Add CHECK constraints in two phases — add without validation, then validate separately — using the `posthog.migration_helpers` helpers.
They take a `model_name` + Django constraint (so Django builds the SQL and tracks model state, no `SeparateDatabaseAndState` and no hand-written SQL), and both phases are idempotent under `bin/migrate` retries (the add skips if the constraint exists, the validate skips if it's already validated).

**Step 1: Add the constraint with NOT VALID** — brief lock, no table scan, enforces new/changed rows only.

```python
from django.db import migrations, models
from django.db.models import Q

from posthog.migration_helpers import AddConstraintNotValid


class Migration(migrations.Migration):
    operations = [
        AddConstraintNotValid(
            model_name="mymodel",
            constraint=models.CheckConstraint(condition=Q(field_value__gt=0), name="mymodel_field_check"),
        ),
    ]
```

**Step 2: Validate the constraint in a separate migration** — scans existing rows under `SHARE UPDATE EXCLUSIVE` (allows normal reads/writes).

```python
from django.db import migrations

from posthog.migration_helpers import ValidateConstraint


class Migration(migrations.Migration):
    operations = [
        ValidateConstraint(model_name="mymodel", name="mymodel_field_check"),
    ]
```

Keep the two phases in **separate migrations** (so the add's brief `ACCESS EXCLUSIVE` lock isn't held through the validate scan), or in the same migration with `atomic = False`.
If validation fails, Django marks the migration unapplied — clean the offending rows and re-run.

**Note:** The same NOT VALID / VALIDATE pattern applies to `FOREIGN KEY` constraints via `AddForeignKeyNotValid` / `ValidateForeignKey` — don't hand-write the `RunSQL`. This matters most when the FK points at a hot table; see [Foreign Keys to Hot Tables](#foreign-keys-to-hot-tables). New nullable FK columns to non-hot tables don't need it — the column starts empty, so there's nothing to validate.

### Key Points

- `NOT VALID` makes constraint addition instant
- Validation happens in background, allows concurrent operations
- `VALIDATE CONSTRAINT` takes a `SHARE UPDATE EXCLUSIVE` lock that allows normal reads/writes but blocks DDL operations
- If validation fails, Django marks the migration as unapplied - clean the offending rows and re-run the validation migration
- Can fix data issues and retry validation without blocking production

The same two-phase pattern exists for **foreign keys** via `AddForeignKeyNotValid` / `ValidateForeignKey` — but note that an FK to a hot table needs extra care, since `ADD CONSTRAINT ... NOT VALID` still briefly locks the _referenced parent_. See [Foreign Keys to Hot Tables](#foreign-keys-to-hot-tables).

## Running Data Migrations

**Problem:** `RunSQL` with `UPDATE` or `DELETE` operations can lock rows for extended periods, especially on large tables. `RunPython` operations can be slow and hold locks.

### Why UPDATE/DELETE Are Dangerous

- **Row locks:** Each updated/deleted row is locked
- **Long transactions:** Large updates hold locks for the entire operation
- **Blocks concurrent updates:** Other operations wait for locks
- **Timeout risk:** Large operations may exceed timeout limits
- **Rollback complexity:** Partial completion is hard to recover from

### Count the rows first

A data migration runs in the deploy hook.
Every Django deploy, in every region, waits until the hook finishes.
A backfill that runs for hours blocks every merge behind it for hours.
Killing the job does not help, because the next sync runs the same migration again.

Before you write a data migration, count the rows it touches in each table, in US and in EU.
Count every table the migration reads or updates, not only the one you expect to be big.
Include expired and soft-deleted rows, because a filter that does not exclude them still scans them.

- **Small (thousands of rows):** a batched `RunPython` in the migration is fine.
- **Large, or not counted:** write a management command, run it after the deploy, and keep the migration to the small tables.
- **Not needed at all:** if new code can read the old value, for example by translating a renamed value when it reads it, you do not need a data change. Make sure every reader translates, including services outside Django. Then the old values can age out or wait for a later cleanup.

### Safe Approach: Batching

Break large updates into small batches with delays between them.

**Pattern 1: Batched UPDATE in RunSQL**

```python
class Migration(migrations.Migration):
    operations = [
        migrations.RunSQL(
            sql="""
                DO $$
                DECLARE
                    batch_size INTEGER := 1000;
                    rows_updated INTEGER;
                BEGIN
                    LOOP
                        UPDATE mymodel
                        SET new_field = 'value'
                        WHERE id IN (
                            SELECT id FROM mymodel
                            WHERE new_field IS NULL
                            LIMIT batch_size
                        );

                        GET DIAGNOSTICS rows_updated = ROW_COUNT;
                        EXIT WHEN rows_updated = 0;

                        PERFORM pg_sleep(0.1);  -- Brief pause between batches
                    END LOOP;
                END $$;
            """
        ),
    ]
```

**Important:** The `DO $$ ... $$` batching runs inside a **single transaction**. Locks persist through the loop and partial progress cannot be committed. For truly chunked updates with intermediate commits, use Python-level batching (Pattern 2) or background jobs.

**Pattern 2: Batched UPDATE in RunPython**

```python
from django.db import migrations
import time

def backfill_in_batches(apps, schema_editor):
    MyModel = apps.get_model('myapp', 'MyModel')
    batch_size = 10000
    updated_count = 0
    last_id = 0

    while True:
        # Walk the primary key. Each batch reads only the next `batch_size` ids.
        ids = list(
            MyModel.objects.filter(id__gt=last_id)
            .order_by('id')
            .values_list('id', flat=True)[:batch_size]
        )

        if not ids:
            break

        # The UPDATE applies the filter, so rows that need no change are skipped.
        updated_count += MyModel.objects.filter(id__in=ids, new_field__isnull=True).update(new_field='default_value')
        last_id = ids[-1]

        print(f"Updated {updated_count} rows...")
        time.sleep(0.1)  # Brief pause between batches

class Migration(migrations.Migration):
    operations = [
        migrations.RunPython(backfill_in_batches),
    ]
```

Do not pick each batch with the filter itself (`filter(new_field__isnull=True)[:batch_size]`, or `WHERE <condition> AND id > last ORDER BY id LIMIT n`).
When the condition matches millions of rows, Postgres finds every match again for each batch before it applies the limit.
That holds even with an index on the condition, for example a GIN index on an array column.
The cost then grows with the square of the row count: a run that looks fast on a test database can take days in production.
Walking the primary key as above reads each row once.

**Pattern 3: Using iterator for memory efficiency**

```python
def process_large_dataset(apps, schema_editor):
    MyModel = apps.get_model('myapp', 'MyModel')

    # Use iterator to avoid loading all rows into memory
    for obj in MyModel.objects.all().iterator(chunk_size=1000):
        obj.new_field = calculate_value(obj)
        obj.save(update_fields=['new_field'])

class Migration(migrations.Migration):
    operations = [
        migrations.RunPython(process_large_dataset),
    ]
```

**Pattern 4: Bulk update for better performance**

```python
def bulk_update_in_batches(apps, schema_editor):
    MyModel = apps.get_model('myapp', 'MyModel')
    batch_size = 1000

    objects_to_update = []

    for obj in MyModel.objects.filter(needs_update=True).iterator(chunk_size=batch_size):
        obj.new_field = calculate_value(obj)
        objects_to_update.append(obj)

        if len(objects_to_update) >= batch_size:
            MyModel.objects.bulk_update(objects_to_update, ['new_field'])
            objects_to_update = []
            print(f"Updated batch of {batch_size} rows")

    # Update remaining objects
    if objects_to_update:
        MyModel.objects.bulk_update(objects_to_update, ['new_field'])

class Migration(migrations.Migration):
    operations = [
        migrations.RunPython(bulk_update_in_batches),
    ]
```

### Key Points for Data Migrations

- **Batch size:** 1,000-10,000 rows per batch (tune based on row size)
- **Add pauses:** Small delays between batches reduce system load
- **Use WHERE clauses:** Limit scope of updates
- **Monitor progress:** Add logging every N rows
- **Count first:** See [Count the rows first](#count-the-rows-first). Large or uncounted tables go in a management command, not in the migration
- **Test on production data:** Run `EXPLAIN` for one batch against a production-sized table before deploying
- **Use `.iterator()`:** Avoids loading all rows into memory
- **Use `.bulk_update()`:** Much faster than individual saves

## Using SeparateDatabaseAndState

`SeparateDatabaseAndState` is a powerful Django operation that separates Django's migration state from actual database changes. This is essential for safe multi-phase deployments.

### When to Use It

1. **Removing models safely** - See [Dropping Tables](#dropping-tables) for the full pattern
2. **Adding models for existing tables** - When a table already exists in the database (created manually or by another system)

### Example: Adding a Model for an Existing Table

```python
class Migration(migrations.Migration):
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name='ExistingTable',
                    fields=[
                        ('id', models.BigAutoField(primary_key=True)),
                        ('name', models.CharField(max_length=255)),
                    ],
                ),
            ],
            database_operations=[],  # Table already exists, just update Django state
        ),
    ]
```

### Why This Matters

- Prevents Django state drift when performing staged operations
- Without this, `makemigrations` may generate incorrect migrations trying to sync the state
- Allows you to separate "what Django thinks exists" from "what actually exists in the database"

## Changing Choices and Help Text

`choices`, `help_text`, `verbose_name`, `validators`, `error_messages`, `editable`, `blank` and `limit_choices_to` never reach the database.
PostHog's `makemigrations` leaves them out when it compares fields (`posthog/management/migration_autodetector.py`), so adding an enum member or editing help text writes no migration.

Do not write that `AlterField` by hand, and do not wrap it in `SeparateDatabaseAndState`.
The migration analyzer points out both (`NonDbAlterFieldPolicy`), because the operation runs no SQL but still takes a `max_migration.txt` slot. It does not block, so migrations generated before this change still pass CI.

A real column change on the same field, such as `max_length` or `null`, still writes a migration, and that migration carries the current choices.
`default` is still compared, because Django reads it from migration state when a column becomes `NOT NULL`.

## General Best Practices

### 1. One Risky Operation Per Migration

Split migrations with multiple risky operations into separate migrations. This makes rollback easier and reduces deployment risk.

```python
# ❌ BAD - Multiple risky operations
class Migration(migrations.Migration):
    operations = [
        migrations.AddIndex(...),  # Risky
        migrations.RunSQL("UPDATE ..."),  # Risky
        migrations.AddField(...),  # Risky
    ]

# ✅ GOOD - Separate migrations
class Migration(migrations.Migration):
    operations = [
        migrations.AddIndex(...),
    ]
```

### 2. Use atomic=False Only for CONCURRENTLY Operations

PostgreSQL's `CONCURRENTLY` operations cannot run inside transactions. Use `atomic=False` **only** when required.

```python
from posthog.migration_helpers import CreateIndexConcurrently


class Migration(migrations.Migration):
    atomic = False  # Required for CONCURRENTLY

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name="mymodel",
                    index=models.Index(fields=["field_name"], name="mymodel_field_idx"),
                ),
            ],
            database_operations=[
                CreateIndexConcurrently(
                    index_name="mymodel_field_idx",
                    table_name="mymodel",
                    columns="(field_name)",
                ),
            ],
        ),
    ]
```

See [Adding Indexes](#adding-indexes) for why the bare `AddIndexConcurrently` form is unsafe and what the helper does under the hood.

**When to use `atomic=False`:**

- `CREATE INDEX CONCURRENTLY` (required — use `CreateIndexConcurrently`, not `AddIndexConcurrently`)
- `DROP INDEX CONCURRENTLY` (required — use `DropIndexConcurrently`, not `RemoveIndexConcurrently`)
- `REINDEX CONCURRENTLY` (required)

**When NOT to use `atomic=False`:**

- Regular DDL operations (AddField, AlterField, RemoveField, etc.)
- Data migrations (RunPython with UPDATE)
- Any operation that should rollback on failure

**Why this matters - the retry problem:**

Our deployment uses `bin/migrate` with retry logic. If a migration fails mid-execution:

- **With `atomic=True` (default)**: Nothing committed, retry works cleanly
- **With `atomic=False`**: Partial changes committed, retry fails with "column already exists" or similar errors

Example of what goes wrong:

```text
Migration with atomic=False:
  Op1: AddField (commits) ✓
  Op2: AddField (lock_timeout, fails) ✗

Retry:
  Op1: AddField → ERROR: column already exists!
```

**If you need both schema changes AND concurrent index creation:**

Split into separate migrations:

1. Migration 1: Schema changes (`atomic=True`, default)
2. Migration 2: Concurrent index (`atomic=False`)

**How atomic=False works:**

With `atomic=False`, each operation in the migration runs in its own transaction and commits individually. This means:

- Order operations to be safe individually - each one commits before the next starts
- If a migration fails midway, earlier operations have already committed and won't roll back
- Always verify schema consistency after failed runs

**For large data backfills:** If you genuinely need `atomic=False` for long-running operations (not just CONCURRENTLY), ensure idempotency with `IF NOT EXISTS`, `WHERE NOT EXISTS`, or run the backfill as a management command after deploy instead.

### 3. Use IF EXISTS / IF NOT EXISTS for Idempotency

Make operations safe to retry by using conditional SQL.

```python
# Safe to run multiple times
migrations.RunSQL(
    sql="CREATE INDEX CONCURRENTLY IF NOT EXISTS myindex ON mytable (field)",
)

migrations.RunSQL(
    sql="DROP INDEX CONCURRENTLY IF EXISTS myindex",
)
```

### 4. Have a Rollback Plan

Before deploying risky migrations:

- Understand what happens if deployment fails mid-migration
- Know which operations can be rolled back and which cannot (e.g., `DeleteModel`, `RemoveField` are irreversible)
- Have a plan to recover from partial completion
- Consider using `SeparateDatabaseAndState` for complex changes
- **Important:** With `atomic=False`, migrations may partially apply changes. If a migration fails, Django won't automatically roll back the changes. Always verify schema consistency after failed runs and be prepared to manually fix partial states.
- Remember that infra team may roll back deployments at any time for any reason (performance issues, alerts, etc.) - plan for this

### 5. Apply the Migration Before Node or Rust Code Reads the Column

Node and Rust services deploy on their own schedule, often before the Django deploy that runs `bin/migrate`, so a merged migration is not yet live when their new image starts.
Code in those services that reads a new table or column needs the migration applied in production first.
For Rust, merge the migration in its own PR and wait for it to deploy, or make the reader tolerate the missing column.
ClickHouse migrations also need their own PR, not stacked under the reader, and so do sqlx migrations with a Rust reader.
CI fails a PR that has ClickHouse migrations and `nodejs/` changes, or sqlx migrations and Rust service changes.
For a Django or sqlx migration and a Node reader, one PR is fine.
The schema check in `nodejs/src/schema-check/` enforces the order on every Node app that connects to the main Postgres.
An app without a write role on it opts out explicitly in the charts repo, because the hook reads the primary.
Each Node image records the Django migrations it needs at build time, and the hook holds the rollout until `django_migrations` has all of them.
If Django has not applied them when the hook's wait ends, the sync fails and the old pods keep serving until a later sync passes.
Besides Django tables in the main database, the check covers the sqlx databases (persons, cyclotron, behavioral cohorts).
Node Jest CI fails when Node SQL reads a table of an app that `products/db_routing.yaml` sends to a product database, or a table with an app prefix that no migration creates.
ClickHouse tables are out of scope.
The hook holds the rollout in the same wait until each sqlx database the app connects to has the sqlx versions the image needs.
A sqlx database that the app has no URL for is skipped, because the app does not connect to it.
A failed sqlx migration of a version the image needs also holds the rollout, and someone has to repair it before sqlx-migrate runs again.
A failed version the image does not need only logs a warning.
A sqlx version does not count when every table its migration names is one that Node does not read, so a drop of a table Node no longer uses does not hold anything.
The hook pushes its Django and sqlx results to the Prometheus Pushgateway as `node_schema_check_` metrics, so alerts can fire on a missing migration that the logs alone would hide.
Column and table drops are the opposite case and stay code-first: remove every reader, deploy, then drop.
The check cannot help there, because Django applies the drop while the old Node pods still read the column.

## Getting Help

If you're unsure about a migration:

1. Ask in #team-devex for review
2. Check the migration risk analyzer output in your PR
3. Test on a production-sized dataset in a staging environment
4. Consider pair-programming the migration with someone experienced

Remember: **It's always safer to split a migration into multiple phases than to try to do everything at once.**
