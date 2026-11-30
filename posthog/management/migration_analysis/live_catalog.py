"""Read-only checks against the database the analyzer runs next to.

CI primes that database with the base branch's schema, so it holds the indexes that raw SQL
migrations created and that Django state does not know about.
"""

from typing import Optional

from django.db import DEFAULT_DB_ALIAS, connections, router

from posthog.product_db_router import get_product_db_routes

# Every index, constraint or view (rewrite rule) that reads the column depends on it in pg_depend,
# including expression and partial indexes, whose expressions and predicates record the columns
# they use.
_COLUMN_NUMBER_SQL = """
    SELECT a.attnum
    FROM pg_attribute a
    WHERE a.attrelid = to_regclass(quote_ident(%s)) AND a.attname = %s AND NOT a.attisdropped
"""
_COLUMN_DEPENDENTS_SQL = """
    SELECT EXISTS (
        SELECT 1
        FROM pg_depend d
        WHERE d.refclassid = 'pg_class'::regclass
          AND d.refobjid = to_regclass(quote_ident(%s))
          AND d.refobjsubid = %s
          AND d.classid IN ('pg_class'::regclass, 'pg_constraint'::regclass, 'pg_rewrite'::regclass)
    )
"""


class LiveColumnDependents:
    """Whether a column has an index, constraint or view in the live catalog."""

    @classmethod
    def _database_alias(cls, app_label: str) -> Optional[str]:
        """The database the app migrates on, or None when it cannot be resolved here."""
        alias = DEFAULT_DB_ALIAS
        for route in get_product_db_routes():
            if route.app_label == app_label:
                alias = f"{route.database}_db_writer"
        if alias not in connections.databases:
            return None
        if not router.allow_migrate(alias, app_label):
            return None
        return alias

    @classmethod
    def may_exist(cls, app_label: str, table: str, column: str) -> bool:
        """False only when the live catalog shows the column and nothing that depends on it.

        A missing database, table or column, or a failed query, returns True, because the
        analyzer then cannot rule a dependent out.
        """
        alias = cls._database_alias(app_label)
        if alias is None:
            return True
        try:
            with connections[alias].cursor() as cursor:
                cursor.execute(_COLUMN_NUMBER_SQL, [table, column])
                row = cursor.fetchone()
                if row is None:
                    return True
                cursor.execute(_COLUMN_DEPENDENTS_SQL, [table, row[0]])
                dependents = cursor.fetchone()
        except Exception:
            return True
        return dependents is None or bool(dependents[0])
