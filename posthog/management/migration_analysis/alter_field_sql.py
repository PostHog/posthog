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
_CATALOG_ONLY_ACTION = re.compile(r'ALTER COLUMN "[^"]+" (?:DROP NOT NULL|DROP DEFAULT)')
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


@frozen
class AlterFieldSql:
    statements: list[str]
    old_type: str
    new_type: str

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
                old_type=str(old_field.db_parameters(connection=connection)["type"]),
                new_type=str(new_field.db_parameters(connection=connection)["type"]),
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
        if _CATALOG_ONLY_ACTION.fullmatch(action):
            return True
        type_change = _TYPE_ACTION.fullmatch(action)
        if type_change is None:
            return False
        return type_change.group("type") == self.new_type and self._widens_text_type()

    def _is_safe_statement(self, statement: str) -> bool:
        match = _ALTER_TABLE.fullmatch(statement.strip().rstrip(";"))
        if match is None:
            return False
        return all(self._is_safe_action(action) for action in _NEXT_ACTION.split(match.group("actions")))

    def first_risky_statement(self) -> Optional[str]:
        for statement in self.statements:
            if not self._is_safe_statement(statement):
                return statement
        return None

    def risk_reason(self, statement: str) -> str:
        if "SET NOT NULL" in statement:
            return "SET NOT NULL scans every row under an ACCESS EXCLUSIVE lock"
        if " TYPE " in statement:
            return f"Column type change ({self.old_type} to {self.new_type}) rewrites or scans the table under an ACCESS EXCLUSIVE lock"
        if "ADD CONSTRAINT" in statement:
            return "Adds a constraint that checks every existing row under a lock (no NOT VALID)"
        if "CREATE" in statement and "INDEX" in statement:
            return "Builds an index without CONCURRENTLY, which blocks writes to the table"
        return "Field alteration runs SQL the analyzer cannot classify"
