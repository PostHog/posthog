"""Utility classes and functions for migration analysis."""

import re
from typing import TYPE_CHECKING, Any, Optional

from django.apps import apps
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState

if TYPE_CHECKING:
    from posthog.management.migration_analysis.models import OperationRisk

# Passing no connection keeps this off the database, so the analysis still runs in CI against a
# schema that does not exist yet.
_loader: Optional[MigrationLoader] = None


def disk_loader() -> Optional[MigrationLoader]:
    global _loader
    if _loader is None:
        try:
            _loader = MigrationLoader(None)
        except Exception:
            return None
    return _loader


def state_before_migration(migration: Any) -> Optional[ProjectState]:
    """Django state as it stands before the migration runs, or None when the graph cannot place it."""
    loader = disk_loader()
    if loader is None:
        return None
    node = (migration.app_label, migration.name)
    try:
        # Django resolves swappable and __first__ sentinels while it builds the graph, so
        # asking for the node beats replaying migration.dependencies, which still holds
        # the raw sentinels that project_state cannot take as nodes.
        return loader.project_state(node, at_end=False)
    except Exception:
        pass
    try:
        return loader.project_state([parent.key for parent in loader.graph.node_map[node].parents])
    except Exception:
        # A migration the graph cannot place is not the analyzer's problem to report.
        return None


class VolatileFunctionDetector:
    """Detects volatile functions in field defaults that cause table rewrites."""

    VOLATILE_PATTERNS = [
        "uuid",
        "random",
        "now",  # datetime.now() is volatile (different from SQL NOW())
        "today",
        "time",
    ]

    @classmethod
    def is_volatile(cls, name: str) -> bool:
        """Check if a function name indicates a volatile function."""
        name_lower = name.lower()
        return any(pattern in name_lower for pattern in cls.VOLATILE_PATTERNS)

    @classmethod
    def is_stable(cls, name: str) -> bool:
        """Check if a function name indicates a stable function (SQL stable functions)."""
        # These are PostgreSQL stable functions that don't cause rewrites
        stable_functions = ["current_timestamp", "current_date", "current_time"]
        return name.lower() in stable_functions


# The dollar quote must follow AS in the same statement, so a single-quoted body cannot match through to a later $$ block.
_FUNCTION_BODY = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\b[^;]*?\bAS\s+(\$\w*\$).*?\1",
    re.IGNORECASE | re.DOTALL,
)
_IDENTIFIER = r'(?:"(?:[^"]|"")+"|\w[\w$]*)'
_ROUTINE_NAME = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+(?:{_IDENTIFIER}\s*\.\s*)?({_IDENTIFIER})",
    re.IGNORECASE,
)
_GAP_BEFORE_ARGS = r"(?:\s|/\*.*?\*/|--[^\n]*\n)*"
_TRIGGER_EXECUTE = re.compile(r"\bEXECUTE\s+(?:FUNCTION|PROCEDURE)\b[^;]*", re.IGNORECASE)
_TRIGGER_EVENT = r"(?:INSERT|UPDATE|DELETE|TRUNCATE)\b(?:\s+OF\s+[\w\s,\"]+?)?"
_TRIGGER_EVENTS = re.compile(
    rf"\b(?:BEFORE|AFTER|INSTEAD\s+OF)\s+{_TRIGGER_EVENT}(?:\s+OR\s+{_TRIGGER_EVENT})*\s+ON\b", re.IGNORECASE
)


def _calls_created_routine(sql: str, without_bodies: str) -> bool:
    # A trigger's EXECUTE FUNCTION names the routine without running it now.
    outside = _TRIGGER_EXECUTE.sub("", without_bodies)
    forms = set().union(*(_call_forms(name) for name in _ROUTINE_NAME.findall(sql)))
    if not forms:
        return False
    names = "|".join(re.escape(form) for form in forms)
    return re.search(rf'(?<![\w$"])(?:{names}){_GAP_BEFORE_ARGS}\(', outside, re.IGNORECASE | re.DOTALL) is not None


def _call_forms(identifier: str) -> set[str]:
    # A call can quote any name, and can leave out the quotes only when the name is a plain identifier.
    name = identifier[1:-1].replace('""', '"') if identifier.startswith('"') else identifier
    forms = {'"' + name.replace('"', '""') + '"'}
    if re.fullmatch(r"\w[\w$]*", name):
        forms.add(name)
    return forms


def sql_run_at_migration_time(sql: str) -> str:
    """The SQL with function bodies and trigger events taken out, because neither runs during the migration.

    A body runs when the function is called, and BEFORE UPDATE ON names the statement that fires the
    trigger. Matching DML keywords in either reads a CREATE TRIGGER as a data change. A DO block runs at
    once, so its body stays. A body also stays when the same SQL calls a routine that it creates, in any
    form (SELECT f(), SELECT * FROM f(), CALL p()).
    """
    without_bodies = _FUNCTION_BODY.sub("CREATE FUNCTION", sql)
    if not _calls_created_routine(sql, without_bodies):
        sql = without_bodies
    return _TRIGGER_EVENTS.sub("ON", sql)


class OperationCategorizer:
    """Categorizes migration operations for combination risk analysis."""

    # Operations that change database schema
    SCHEMA_OPERATIONS = {
        "AddField",
        "RemoveField",
        "AlterField",
        "RenameField",
        "AddIndex",
        "AddConstraint",
        "CreateModel",
        "DeleteModel",
    }

    # SQL keywords that indicate different operation types
    DML_KEYWORDS = ["UPDATE", "DELETE", "INSERT"]
    DDL_KEYWORDS = ["CREATE INDEX", "ALTER TABLE", "ADD COLUMN"]

    def __init__(self, operation_risks: list["OperationRisk"]):
        self.operation_risks = operation_risks
        self.dml_ops: list[tuple[int, OperationRisk]] = []
        self.ddl_ops: list[tuple[int, OperationRisk]] = []
        self.schema_ops: list[tuple[int, OperationRisk]] = []
        self.runsql_ops: list[tuple[int, OperationRisk]] = []
        self.runpython_ops: list[tuple[int, OperationRisk]] = []
        self.addindex_ops: list[tuple[int, OperationRisk]] = []
        self.high_risk_ops: list[tuple[int, OperationRisk]] = []
        self._categorize()

    def _categorize(self):
        """Categorize all operations by type."""
        for idx, op_risk in enumerate(self.operation_risks):
            if op_risk.type == "RunSQL":
                self._categorize_runsql(idx, op_risk)
            elif op_risk.type == "RunPython":
                self.runpython_ops.append((idx, op_risk))
            elif op_risk.type == "AddIndex":
                self.addindex_ops.append((idx, op_risk))
            elif op_risk.type in self.SCHEMA_OPERATIONS:
                self.schema_ops.append((idx, op_risk))

            # Track high-risk operations (score 4+)
            if op_risk.score >= 4:
                self.high_risk_ops.append((idx, op_risk))

    def _categorize_runsql(self, idx, op_risk):
        """Categorize a RunSQL operation as DML or DDL."""
        self.runsql_ops.append((idx, op_risk))

        sql_upper = str(op_risk.details.get("sql", "")).upper() if op_risk.details else ""

        # Skip categorization for safe non-blocking operations
        # These don't need DDL isolation warnings
        if "CONCURRENTLY" in sql_upper and ("INDEX" in sql_upper or "REINDEX" in sql_upper):
            return  # Don't categorize as DDL or DML

        # Skip for safe constraint operations
        if (
            ("ADD" in sql_upper and "CONSTRAINT" in sql_upper and "NOT VALID" in sql_upper)
            or ("VALIDATE" in sql_upper and "CONSTRAINT" in sql_upper)
            or ("DROP" in sql_upper and "CONSTRAINT" in sql_upper)
            or ("ADD" in sql_upper and "CONSTRAINT" in sql_upper and "USING INDEX" in sql_upper)
            or ("COMMENT ON" in sql_upper)
            or ("SET STATISTICS" in sql_upper)
            or ("SET (FILLFACTOR" in sql_upper)
        ):
            return  # Don't categorize as DDL - these are safe/metadata operations

        # Use word boundaries to avoid false positives like UPDATE_TIME matching UPDATE
        for kw in self.DML_KEYWORDS:
            if re.search(r"\b" + re.escape(kw) + r"\b", sql_upper):
                self.dml_ops.append((idx, op_risk))
                break

        for kw in self.DDL_KEYWORDS:
            # DDL keywords may have spaces, so escape and replace spaces with \s+
            pattern = r"\b" + re.escape(kw).replace(r"\ ", r"\s+") + r"\b"
            if re.search(pattern, sql_upper):
                self.ddl_ops.append((idx, op_risk))
                break

    @property
    def has_dml(self) -> bool:
        return len(self.dml_ops) > 0

    @property
    def has_ddl(self) -> bool:
        return len(self.ddl_ops) > 0

    @property
    def has_schema_changes(self) -> bool:
        return len(self.schema_ops) > 0

    @property
    def has_runpython(self) -> bool:
        return len(self.runpython_ops) > 0

    @property
    def has_multiple_indexes(self) -> bool:
        return len(self.addindex_ops) > 1

    @property
    def has_multiple_high_risk(self) -> bool:
        return len(self.high_risk_ops) > 1

    def format_operation_refs(self, ops: list[tuple[int, "OperationRisk"]]) -> str:
        """Format operation references like '#3 RunSQL, #5 AddField'."""
        return ", ".join(f"#{idx + 1} {op.type}" for idx, op in ops)


def check_drop_properly_staged(
    target_type: str, table_name: str, migration: Any, loader: Any, field_name: Optional[str] = None
) -> bool:
    """
    Check if a DROP operation (table or column) was preceded by proper state removal.

    Args:
        target_type: Either "table" or "column"
        table_name: Name of table (e.g., "posthog_namedquery" or "llm_analytics_evaluation")
        migration: The migration object containing the DROP operation
        loader: Django MigrationLoader with migration history
        field_name: Column name (required for target_type="column", e.g., "prompt")

    Returns:
        True if drop was properly staged (state removed in prior migration),
        False otherwise

    Patterns checked:
    - For "table": SeparateDatabaseAndState with DeleteModel for the model
    - For "column": SeparateDatabaseAndState with RemoveField for the model+field
    """
    # A table a live model still owns is not an orphaned table: the model moved to another app or
    # the name was reused there. This app's history still holds the old CreateModel and a later
    # DeleteModel, so the staged-drop walk below would match a stale mapping and validate a drop of
    # a live, in-use table. Refuse it here so the drop stays BLOCKED.
    if target_type == "table" and _table_owned_by_live_model(table_name):
        return False

    if not loader or not hasattr(loader, "disk_migrations"):
        return False

    # Extract model name from table name
    # posthog_namedquery -> NamedQuery
    # llm_analytics_evaluation (app=llm_analytics) -> Evaluation
    app_label = getattr(migration, "app_label", None)
    model_name = (
        _model_name_for_table(app_label, table_name)
        or _model_name_from_history(app_label, table_name, loader)
        or _extract_model_name_from_table(table_name, app_label)
    )
    if not model_name:
        return False

    # For column drops, field_name is required
    if target_type == "column" and not field_name:
        return False

    # Walk back through migration history via dependencies. A later migration can add the field or
    # model back after its state removal, so only the latest migration that touches it counts.
    # Migration names in one app sort in the order the migrations run.
    latest_removal: Optional[str] = None
    latest_addition: Optional[str] = None
    visited = set()
    to_check = list(getattr(migration, "dependencies", []))

    while to_check:
        dependency_key = to_check.pop(0)

        # Avoid cycles
        if dependency_key in visited:
            continue
        visited.add(dependency_key)

        # Get the migration
        parent_migration = loader.disk_migrations.get(dependency_key)
        if not parent_migration:
            continue

        # A state operation names a model of its own app, so a same-named model removed in another
        # app proves nothing about this table.
        if dependency_key[0] == app_label:
            name = dependency_key[1]
            if _migration_removed_from_state(parent_migration, target_type, model_name, field_name):
                latest_removal = max(latest_removal or name, name)
            if _migration_added_to_state(parent_migration, target_type, model_name, field_name):
                latest_addition = max(latest_addition or name, name)

        # Continue walking back through dependencies
        if hasattr(parent_migration, "dependencies"):
            to_check.extend(parent_migration.dependencies)

    if latest_removal is None:
        return False
    return latest_addition is None or latest_removal > latest_addition


def _table_owned_by_live_model(table_name: str) -> bool:
    """True if any app's live model currently maps to this table.

    The staged-drop check resolves a dropped table back to the model that created it and looks for a
    prior DeleteModel. That mapping goes stale when a table is moved to another app (or reused under
    the same name) while keeping its db_table, because the origin app still has both the CreateModel
    and a DeleteModel in its history. Scanning every app's live models catches the table that is
    still owned, so a drop of it is not mistaken for a retired-table cleanup. Auto-created
    many-to-many through tables count as owned: no model class declares them, but an M2M field does.
    """
    return any(model._meta.db_table == table_name for model in apps.get_models(include_auto_created=True))


def _model_name_for_table(app_label: Optional[str], table_name: str) -> Optional[str]:
    """Resolve the model whose db_table matches via the app registry. Handles custom db_table
    names the string heuristic can't (e.g. legacy llm_analytics_* tables owned by the
    ai_observability app). Returns None for models no longer in the registry (deleted models);
    callers fall back to the migration history."""
    if not app_label:
        return None
    try:
        app_config = apps.get_app_config(app_label)
    except LookupError:
        return None
    for model in app_config.get_models():
        if model._meta.db_table == table_name:
            return model.__name__
    return None


def _model_name_from_history(app_label: Optional[str], table_name: str, loader: Any) -> Optional[str]:
    """Resolve the model that created a table from the app's migration history.

    The registry lookup only sees live models, so a model that was deleted, or one that moved to
    a new db_table, leaves its old table unresolvable there. The CreateModel that declared the
    table still records the mapping.

    `disk_migrations` has no order, so walk it by migration name and keep the last match. A table
    name that two models used over time then resolves to the more recent one, deterministically.
    """
    if not app_label or not loader or not hasattr(loader, "disk_migrations"):
        return None

    latest_owner: Optional[str] = None
    for key, historical_migration in sorted(loader.disk_migrations.items(), key=lambda item: item[0]):
        if key[0] != app_label:
            continue
        for op in _create_model_operations(getattr(historical_migration, "operations", [])):
            name = getattr(op, "name", "")
            created_table = (getattr(op, "options", None) or {}).get("db_table") or f"{app_label}_{name.lower()}"
            if created_table == table_name:
                latest_owner = name
    return latest_owner


def _create_model_operations(operations: Any) -> list[Any]:
    """Collect CreateModel operations, including those staged inside SeparateDatabaseAndState."""
    found = []
    for op in operations:
        if op.__class__.__name__ == "SeparateDatabaseAndState":
            found.extend(_create_model_operations(getattr(op, "state_operations", [])))
        elif op.__class__.__name__ == "CreateModel":
            found.append(op)
    return found


def _extract_model_name_from_table(table_name: str, app_label: Optional[str] = None) -> Optional[str]:
    """
    Extract Django model name from table name.

    Examples:
        posthog_namedquery -> NamedQuery
        posthog_old_model -> OldModel
        llm_analytics_evaluation (app=llm_analytics) -> Evaluation
        my_app_some_table -> SomeTable

    Args:
        table_name: Database table name (e.g., "posthog_namedquery", "llm_analytics_evaluation")
        app_label: Optional app label to strip (e.g., "llm_analytics"). If not provided, assumes single-word app.
    """
    parts = table_name.split("_")
    if len(parts) < 2:
        return None

    # If app_label provided, strip it from the table name
    if app_label:
        # app_label might be multi-word (e.g., "llm_analytics")
        app_parts = app_label.split("_") if "_" in app_label else [app_label]
        # Check if table starts with app parts
        if parts[: len(app_parts)] == app_parts:
            model_parts = parts[len(app_parts) :]
        else:
            # Handle custom db_table with "posthog_" prefix and joined app label
            # e.g., posthog_datamodelingnode (app=data_modeling) -> node
            joined_prefix = "posthog_" + app_label.replace("_", "")
            if table_name.startswith(joined_prefix):
                remainder = table_name[len(joined_prefix) :]
                model_parts = remainder.split("_") if remainder else []
            else:
                # Fallback: assume single-word app
                model_parts = parts[1:]
    else:
        # Skip first part (assumed to be app label like 'posthog')
        model_parts = parts[1:]

    if not model_parts:
        return None

    # Join remaining parts and convert to PascalCase
    model_name = "".join(word.capitalize() for word in model_parts)

    return model_name


def _field_owns_column(state_field_name: str, column_name: str) -> bool:
    """True when a field removed from Django state owns the column a later migration drops.

    A foreign key needs the suffix: state calls the field `owner`, and the column it owns is
    `owner_id`. Django refuses a second field named `owner_id` on a model that already has
    `owner`, so the suffix cannot match a different field by accident.
    """
    state_field_name = state_field_name.lower()
    return column_name.lower() in (state_field_name, f"{state_field_name}_id")


def _migration_removed_from_state(
    migration: Any, target_type: str, model_name: str, field_name: Optional[str] = None
) -> bool:
    """
    Check if a migration removed a model or field from Django state.

    Looks for SeparateDatabaseAndState operations with:
    - DeleteModel (for target_type="table")
    - RemoveField (for target_type="column")
    """
    if not hasattr(migration, "operations"):
        return False

    for op in migration.operations:
        # Only check SeparateDatabaseAndState operations
        if op.__class__.__name__ != "SeparateDatabaseAndState":
            continue

        if not hasattr(op, "state_operations"):
            continue

        for state_op in op.state_operations:
            if target_type == "table":
                # Check for DeleteModel
                if state_op.__class__.__name__ != "DeleteModel":
                    continue

                # Check if the model name matches (case-insensitive)
                deleted_model_name = getattr(state_op, "name", "")
                if deleted_model_name.lower() == model_name.lower():
                    return True

            elif target_type == "column":
                # Check for RemoveField
                if state_op.__class__.__name__ != "RemoveField":
                    continue

                # Check if both model and field match (case-insensitive)
                removed_model_name = getattr(state_op, "model_name", "")
                removed_field_name = getattr(state_op, "name", "")

                if (
                    removed_model_name.lower() == model_name.lower()
                    and field_name
                    and _field_owns_column(removed_field_name, field_name)
                ):
                    return True

    return False


def _migration_added_to_state(
    migration: Any, target_type: str, model_name: str, field_name: Optional[str] = None
) -> bool:
    """Check if a migration added the model or field to Django state, directly or inside SeparateDatabaseAndState."""
    operations = list(getattr(migration, "operations", []))
    for op in list(operations):
        if op.__class__.__name__ == "SeparateDatabaseAndState":
            operations.extend(getattr(op, "state_operations", []))

    for op in operations:
        op_type = op.__class__.__name__
        if target_type == "table" and op_type == "CreateModel":
            if getattr(op, "name", "").lower() == model_name.lower():
                return True
        if target_type == "column" and op_type == "AddField" and field_name:
            if getattr(op, "model_name", "").lower() == model_name.lower() and _field_owns_column(
                getattr(op, "name", ""), field_name
            ):
                return True
    return False
