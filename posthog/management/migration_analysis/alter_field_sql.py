"""The SQL Django emits for an AlterField on Postgres, and which of it is safe under live traffic."""

import re
from typing import Any, Optional

from django.db import connection
from django.db.backends.postgresql.schema import DatabaseSchemaEditor
from django.db.migrations.state import ProjectState

from posthog.dataclasses import frozen

_ALTER_TABLE = re.compile(r'ALTER TABLE "[^"]+" (?P<actions>.+)', re.DOTALL)
# Postgres takes several actions in one ALTER TABLE, and Django joins them with ", ".
_NEXT_ACTION = re.compile(r",\s*(?=ALTER COLUMN )")
_DROP_NOT_NULL_ACTION = re.compile(r'ALTER COLUMN "[^"]+" DROP NOT NULL')
_DROP_DEFAULT_ACTION = re.compile(r'ALTER COLUMN "[^"]+" DROP DEFAULT')
_TYPE_ACTION = re.compile(
    r'ALTER COLUMN "(?P<column>[^"]+)" TYPE (?P<type>[\w()]+)(?: USING "(?P=column)"::(?P=type))?'
)
_VARCHAR = re.compile(r"varchar(?:\((?P<length>\d+)\))?")


class _NeedsDatabase(Exception):
    pass


class _OfflineSchemaEditor(DatabaseSchemaEditor):
    """Collects the SQL of a schema change and never opens a cursor.

    A change whose SQL depends on the live catalog (a constraint or index name, a sequence, a
    collation) raises instead. The analyzer cannot judge that SQL from the migration alone.
    """

    def execute(self, sql: Any, params: Any = ()) -> None:
        # Merging parameters into the SQL needs a live connection on Postgres.
        if params:
            raise _NeedsDatabase()
        self.collected_sql.append(str(sql))

    def _constraint_names(self, *args: Any, **kwargs: Any) -> list[str]:
        raise _NeedsDatabase()

    def _get_sequence_name(self, table: str, column: str) -> Optional[str]:
        raise _NeedsDatabase()

    def _is_collation_deterministic(self, collation_name: str) -> bool:
        raise _NeedsDatabase()


def _covers(item: Any, names: set[str]) -> bool:
    """True when an index or constraint from the model state may cover one of the names.

    Expressions and conditions are matched by substring, so a false match keeps the change
    flagged, which is the safe side.
    """
    fields = {name.lstrip("-") for name in getattr(item, "fields", ())}
    fields |= set(getattr(item, "include", None) or ())
    if names & fields:
        return True
    parts = [*getattr(item, "expressions", ()), getattr(item, "condition", None)]
    return any(part is not None and any(name in repr(part) for name in names) for part in parts)


def _field_is_indexed(model: Any, field: Any) -> bool:
    """True when the model state holds an index or constraint that may cover the field.

    Postgres rebuilds an expression or partial index on a column whose type changes, even when the
    change needs no rewrite. The analyzer cannot see the live indexes, so it treats every index or
    constraint on the field in the model state as one that may need the rebuild.
    """
    if field.db_index or field.unique or field.primary_key:
        return True
    names = {field.name, field.column}
    meta = model._meta
    if any(_covers(item, names) for item in [*meta.indexes, *meta.constraints]):
        return True
    return any(names & set(group) for group in [*meta.unique_together, *getattr(meta, "index_together", ())])


@frozen
class AlterFieldSql:
    statements: list[str]
    table: str
    column: str
    old_type: str
    new_type: str
    old_field_indexed: bool
    old_has_db_default: bool
    new_null: bool

    @classmethod
    def collect(cls, from_state: ProjectState, app_label: str, op: Any) -> Optional["AlterFieldSql"]:
        """Run the AlterField against an offline schema editor, or return None when that is not possible."""
        try:
            from_model = from_state.apps.get_model(app_label, op.model_name)
            to_state = from_state.clone()
            op.state_forwards(app_label, to_state)
            to_model = to_state.apps.get_model(app_label, op.model_name)
            old_field = from_model._meta.get_field(op.name)
            new_field = to_model._meta.get_field(op.name)
            editor = _OfflineSchemaEditor(connection, collect_sql=True, atomic=False)
            editor.deferred_sql = []
            # Calls the schema editor directly rather than op.database_forwards, because a product
            # app routed to its own database would make the router skip the change on this one.
            editor.alter_field(from_model, old_field, new_field)
            statements = editor.collected_sql + [str(statement) for statement in editor.deferred_sql]
            return cls(
                statements=statements,
                table=from_model._meta.db_table,
                column=old_field.column,
                old_type=str(old_field.db_parameters(connection=connection)["type"]),
                new_type=str(new_field.db_parameters(connection=connection)["type"]),
                old_field_indexed=_field_is_indexed(from_model, old_field),
                old_has_db_default=old_field.has_db_default(),
                new_null=new_field.null,
            )
        except Exception:
            return None

    def _widens_text_type(self) -> bool:
        """True for varchar(n) to a longer varchar, to an unbounded varchar, or to text.

        Postgres accepts these without a rewrite or a scan, because every old value is still valid.
        """
        old = _VARCHAR.fullmatch(self.old_type)
        if old is None:
            return False
        if self.new_type == "text":
            return True
        new = _VARCHAR.fullmatch(self.new_type)
        if new is None:
            return False
        if new.group("length") is None:
            return True
        if old.group("length") is None:
            return False
        return int(new.group("length")) >= int(old.group("length"))

    def _is_safe_action(self, action: str) -> bool:
        if _DROP_NOT_NULL_ACTION.fullmatch(action):
            return True
        if _DROP_DEFAULT_ACTION.fullmatch(action):
            # Without a db_default the DROP DEFAULT only removes the default Django set for the
            # change itself. Dropping a db_default from a NOT NULL column breaks inserts from the
            # old release that leave the column to its default.
            return not self.old_has_db_default or self.new_null
        type_change = _TYPE_ACTION.fullmatch(action)
        if type_change is None:
            return False
        return type_change.group("type") == self.new_type and self._widens_text_type() and not self.old_field_indexed

    def _risky_part(self, statement: str) -> Optional[str]:
        """The action or statement that keeps this SQL from being safe, or None when all of it is safe."""
        match = _ALTER_TABLE.fullmatch(statement.strip().rstrip(";"))
        if match is None:
            return statement
        for action in _NEXT_ACTION.split(match.group("actions")):
            if not self._is_safe_action(action):
                return action
        return None

    def changes_column_type(self) -> bool:
        return any(" TYPE " in statement for statement in self.statements)

    def first_risky_part(self) -> Optional[str]:
        for statement in self.statements:
            risky_part = self._risky_part(statement)
            if risky_part is not None:
                return risky_part
        return None

    def risk_reason(self, risky_part: str) -> str:
        if "SET NOT NULL" in risky_part:
            return "SET NOT NULL scans every row under an ACCESS EXCLUSIVE lock"
        if "DROP DEFAULT" in risky_part:
            return "Drops the db_default of a NOT NULL column, so inserts from the old release that rely on it fail during the deploy"
        if " TYPE " in risky_part and self._widens_text_type():
            return f"Column type change ({self.old_type} to {self.new_type}) needs no rewrite, but Postgres rebuilds an expression or partial index on the column, and the analyzer cannot see the live indexes"
        if " TYPE " in risky_part:
            return f"Column type change ({self.old_type} to {self.new_type}) rewrites or scans the table under an ACCESS EXCLUSIVE lock"
        if "ADD CONSTRAINT" in risky_part:
            return "Adds a constraint that checks every existing row under a lock (no NOT VALID)"
        if "CREATE" in risky_part and "INDEX" in risky_part:
            return "Builds an index without CONCURRENTLY, which blocks writes to the table"
        return "Field alteration runs SQL the analyzer cannot classify"
