"""Dump PostHog's `system.*` table catalog (names, columns, types, descriptions) to JSON. Needs no database."""

import os
import sys
import json

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "posthog.settings")
import django

django.setup()
from posthog.hogql.database.models import DatabaseField, ExpressionField, Table, TableNode  # noqa: E402
from posthog.hogql.database.schema.information_schema import _field_type_name  # noqa: E402
from posthog.hogql.database.schema.system import SystemTables  # noqa: E402

out: list[dict[str, object]] = []


def walk(prefix: str, node: TableNode) -> None:
    for name, child in sorted(node.children.items()):
        full = f"{prefix}.{name}"
        if child.table is not None and isinstance(child.table, Table) and not child.hidden:
            cols = []
            for fname, f in child.table.fields.items():
                if isinstance(f, DatabaseField) and not getattr(f, "hidden", False):
                    cols.append(
                        {
                            "name": fname,
                            "type": _field_type_name(f),
                            "kind": "expression" if isinstance(f, ExpressionField) else "column",
                            "nullable": bool(getattr(f, "nullable", False)),
                            "description": getattr(f, "description", None),
                        }
                    )
            out.append({"name": full, "description": getattr(child.table, "description", None), "columns": cols})
        if child.children:
            walk(full, child)


walk("system", SystemTables())
json.dump(out, open(sys.argv[1], "w"), indent=1)
