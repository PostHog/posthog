import re
from typing import TYPE_CHECKING, cast
from uuid import UUID

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from trino.exceptions import TrinoUserError

from posthog.models import Team

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.managed_warehouse.backend.trino_model_aliases import (
    ModelAlias,
    ModelAliasPublisher,
    ModelAliasReconciliation,
    reconcile_trino_model_aliases,
)

if TYPE_CHECKING:
    from trino.dbapi import Cursor

MODEL_ID = UUID("12345678-1234-5678-1234-567812345678")
OTHER_ID = UUID("abcdefab-1234-5678-1234-567812345678")
TABLE = f"model_{MODEL_ID.hex}"
SCHEMA = '"catalog"."posthog_data_modeling_team_42"'


def view_ddl(name: str, comment: str | None) -> str:
    header = f"CREATE VIEW catalog.posthog_data_modeling_team_42.{name}"
    if comment is not None:
        header += " COMMENT '" + comment.replace("'", "''") + "'"
    return f"{header} SECURITY INVOKER AS\nSELECT *\nFROM\n  catalog.posthog_data_modeling_team_42.{TABLE}"


def trino_error(name: str) -> TrinoUserError:
    return TrinoUserError({"errorName": name, "errorType": "USER_ERROR", "message": name}, "query-1")


class FakeTrinoCursor:
    def __init__(
        self,
        *,
        relations: list[tuple[str, str]],
        views: dict[str, str | TrinoUserError] | None = None,
        columns: list[tuple[str, str, str]] | None = None,
        show_columns: list[tuple[str, ...]] | None = None,
    ) -> None:
        self.relations = relations
        self.views = views or {}
        self.columns = columns or []
        self.show_columns = show_columns or []
        self.statements: list[str] = []
        self.parameters: list[list[str] | None] = []
        self._rows: list[tuple[str, ...]] = []

    def execute(self, sql: str, parameters: list[str] | None = None) -> None:
        self.statements.append(sql)
        self.parameters.append(parameters)
        # The per-org service credential has no grant on the system catalog.
        if re.search(r"\bsystem\.", sql):
            raise trino_error("PERMISSION_DENIED")
        if "information_schema.tables" in sql:
            self._rows = list(self.relations)
        elif "information_schema.columns" in sql:
            self._rows = list(self.columns)
        elif sql.startswith("SHOW CREATE VIEW "):
            ddl = next(
                (ddl for name, ddl in self.views.items() if sql == f'SHOW CREATE VIEW {SCHEMA}."{name}"'),
                None,
            )
            if ddl is None:
                raise trino_error("TABLE_NOT_FOUND")
            if isinstance(ddl, TrinoUserError):
                raise ddl
            self._rows = [(ddl,)]
        elif sql.startswith("SHOW COLUMNS "):
            self._rows = list(self.show_columns)
        else:
            self._rows = []

    def fetchall(self) -> list[tuple[str, ...]]:
        return self._rows

    def close(self) -> None:
        pass

    @property
    def writes(self) -> list[str]:
        return [sql for sql in self.statements if sql.startswith(("CREATE ", "DROP "))]


def reconcile(
    models: list[ModelAlias],
    *,
    relations: list[tuple[str, str]] | None = None,
    comments: dict[str, str] | None = None,
    views: dict[str, str | TrinoUserError] | None = None,
    columns: list[tuple[str, str, str]] | None = None,
) -> tuple[FakeTrinoCursor, ModelAliasReconciliation]:
    cursor = FakeTrinoCursor(
        relations=relations if relations is not None else [(TABLE, "BASE TABLE")],
        views={**{name: view_ddl(name, comment) for name, comment in (comments or {}).items()}, **(views or {})},
        columns=columns if columns is not None else [(TABLE, "amount", "bigint")],
    )
    result = ModelAliasPublisher(cast("Cursor", cursor), "catalog", 42, lambda: None).reconcile(models)
    return cursor, result


def alias(name: str = "daily_revenue") -> ModelAlias:
    return ModelAlias(saved_query_id=MODEL_ID, name=name, table_name=TABLE)


def published_comment() -> str:
    cursor, _ = reconcile([alias()])
    match = re.search("COMMENT '([^']+)'", cursor.writes[-1])
    assert match
    return match.group(1)


@pytest.mark.parametrize("name", ["daily_revenue", 'reporting.daily_"revenue', "select"])
def test_publishes_quoted_invoker_view_without_rewriting_physical_tables(name: str) -> None:
    cursor, result = reconcile([alias(name)])
    sql = cursor.writes[-1]
    escaped = name.replace('"', '""')
    assert sql.startswith(f'CREATE VIEW {SCHEMA}."{escaped}" COMMENT ')
    assert sql.endswith(f'SECURITY INVOKER AS SELECT * FROM {SCHEMA}."{TABLE}"')
    assert result.published == 1
    assert result.errors == ()


@pytest.mark.parametrize("change", ["none", "columns", "rename", "delete", "missing_table"])
def test_reconciles_published_alias_lifecycle(change: str) -> None:
    models = [] if change == "delete" else [alias("daily_sales" if change == "rename" else "daily_revenue")]
    relations = [(TABLE, "BASE TABLE"), ("daily_revenue", "VIEW")]
    if change == "missing_table":
        relations = [("daily_revenue", "VIEW")]
    cursor, result = reconcile(
        models,
        relations=relations,
        comments={"daily_revenue": published_comment()},
        columns=[(TABLE, "amount", "double" if change == "columns" else "bigint")],
    )
    statements = cursor.writes
    if change == "none":
        assert statements == []
        assert result.unchanged == 1
    elif change == "columns":
        assert len(statements) == 1
        assert statements[0].startswith(f'CREATE OR REPLACE VIEW {SCHEMA}."daily_revenue" ')
    else:
        assert statements[0] == f'DROP VIEW IF EXISTS {SCHEMA}."daily_revenue"'
        assert result.removed == 1
        if change == "rename":
            assert statements[1].startswith(f'CREATE VIEW {SCHEMA}."daily_sales" ')
        else:
            assert len(statements) == 1


@pytest.mark.parametrize(
    "definition, owned",
    [
        ("plain_names", True),
        ("quoted_names", True),
        ("no_comment", False),
        ("comment_only_in_query", False),
        ("comment_inside_quoted_name", False),
        ("missing_view", False),
    ],
)
def test_reads_alias_ownership_from_the_view_definition(definition: str, owned: bool) -> None:
    comment = published_comment()
    escaped = comment.replace("'", "''")
    definitions: dict[str, str | TrinoUserError] = {
        "plain_names": view_ddl("daily_revenue", comment),
        "quoted_names": view_ddl('"daily_revenue"', comment).replace(
            "VIEW catalog.posthog_data_modeling_team_42.", 'VIEW "catalog"."posthog_data_modeling_team_42".'
        ),
        "no_comment": view_ddl("daily_revenue", None),
        "comment_only_in_query": view_ddl("daily_revenue", None) + f" WHERE note = 'COMMENT ''{escaped}'''",
        "comment_inside_quoted_name": view_ddl(f"\"daily_revenue COMMENT '{escaped}'\"", None),
        "missing_view": trino_error("TABLE_NOT_FOUND"),
    }
    cursor, result = reconcile(
        [alias()],
        relations=[(TABLE, "BASE TABLE"), ("daily_revenue", "VIEW")],
        views={"daily_revenue": definitions[definition]},
    )
    assert f'SHOW CREATE VIEW {SCHEMA}."daily_revenue"' in cursor.statements
    assert cursor.writes == []
    if owned:
        assert result == ModelAliasReconciliation(unchanged=1)
    else:
        assert result.errors == (f"{MODEL_ID}: alias conflicts with an existing relation; choose another name",)


def test_view_definition_errors_other_than_a_missing_view_propagate() -> None:
    with pytest.raises(TrinoUserError):
        reconcile(
            [alias()],
            relations=[(TABLE, "BASE TABLE"), ("daily_revenue", "VIEW")],
            views={"daily_revenue": trino_error("PERMISSION_DENIED")},
        )


@pytest.mark.parametrize("conflict", ["table", "view", "other_team", "duplicate", "reserved_physical"])
def test_does_not_overwrite_conflicting_relations(conflict: str) -> None:
    models = [alias()]
    relations = [(TABLE, "BASE TABLE")]
    comments = {}
    if conflict in {"table", "view", "other_team"}:
        relations.append(("daily_revenue", "BASE TABLE" if conflict == "table" else "VIEW"))
        comments = {"daily_revenue": "posthog:model-alias:99:unrelated"}
    else:
        models.append(
            ModelAlias(
                saved_query_id=OTHER_ID,
                name="daily_revenue" if conflict == "duplicate" else "other_model",
                table_name="other_table" if conflict == "duplicate" else "daily_revenue",
            )
        )
    cursor, result = reconcile(models, relations=relations, comments=comments)
    assert cursor.writes == []
    assert result.errors
    assert result.published == 0


def test_legacy_physical_name_already_serves_as_logical_name() -> None:
    cursor, result = reconcile([alias(TABLE)])
    assert cursor.writes == []
    assert result.errors == ()


class TestModelAliasScoping(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            patch("products.managed_warehouse.backend.trino_model_aliases.is_dev_mode", return_value=False)
        )

    def test_reconciles_only_live_materialized_models_for_the_requested_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        DataWarehouseSavedQuery.objects.create(
            team=other_team, name="Reporting.Orders", query={"query": "SELECT 1"}, is_materialized=True
        )
        DataWarehouseSavedQuery.objects.create(
            id=MODEL_ID, team=self.team, name="Reporting.Orders", query={"query": "SELECT 1"}, is_materialized=True
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="deleted", query={"query": "SELECT 1"}, is_materialized=True, deleted=True
        )
        DataWarehouseSavedQuery.objects.create(
            team=self.team, name="ephemeral", query={"query": "SELECT 1"}, is_materialized=False
        )
        with (
            patch("products.managed_warehouse.backend.trino_model_aliases.connect_managed_warehouse_trino") as connect,
            patch.object(ModelAliasPublisher, "reconcile") as publish,
            patch("posthog.ph_client.feature_enabled_or_false", return_value=True),
        ):
            reconcile_trino_model_aliases(self.team.pk, lambda: None)
        connect.assert_called_once_with(
            str(self.organization.id),
            principal=f"posthog:trino-model-aliases:team:{self.team.pk}",
            source="posthog-materialization",
        )
        publish.assert_called_once_with([alias("reporting.orders")], None)
        connect.return_value.__enter__.return_value.cursor.return_value.execute.assert_not_called()

    def test_disabled_team_stops_before_connecting(self) -> None:
        with (
            patch("posthog.ph_client.feature_enabled_or_false", return_value=False),
            patch("products.managed_warehouse.backend.trino_model_aliases.connect_managed_warehouse_trino") as connect,
        ):
            assert reconcile_trino_model_aliases(self.team.pk, lambda: None) == ModelAliasReconciliation(active=False)
        connect.assert_not_called()

    def test_empty_team_cleans_up_owned_aliases_then_stops(self) -> None:
        with (
            patch("posthog.ph_client.feature_enabled_or_false", return_value=True),
            patch("products.managed_warehouse.backend.trino_model_aliases.connect_managed_warehouse_trino") as connect,
        ):
            cursor = FakeTrinoCursor(
                relations=[("old_alias", "VIEW")],
                views={"old_alias": view_ddl("old_alias", f"posthog:model-alias:{self.team.pk}:old")},
            )
            connection = connect.return_value.__enter__.return_value
            connection.cursor.return_value = cursor
            connection.catalog = "catalog"
            assert reconcile_trino_model_aliases(self.team.pk, lambda: None) == ModelAliasReconciliation(
                removed=1, active=False
            )
            assert cursor.writes == [
                f'DROP VIEW IF EXISTS "catalog"."posthog_data_modeling_team_{self.team.pk}"."old_alias"'
            ]


@pytest.mark.parametrize("exists", [False, True])
def test_targeted_refresh_reads_only_requested_metadata_and_leaves_other_aliases(exists: bool) -> None:
    cursor = FakeTrinoCursor(
        relations=[(TABLE, "BASE TABLE"), *([("daily_revenue", "VIEW")] if exists else [])],
        views={"daily_revenue": view_ddl("daily_revenue", published_comment())} if exists else {},
        show_columns=[("amount", "bigint", "", "")],
    )
    result = ModelAliasPublisher(cast("Cursor", cursor), "catalog", 42, lambda: None).reconcile(
        [alias(), ModelAlias(saved_query_id=OTHER_ID, name="unrelated", table_name="other_table")], (str(MODEL_ID),)
    )
    statements = cursor.statements
    assert cursor.parameters[0] == ["posthog_data_modeling_team_42", "daily_revenue", TABLE]
    assert not any("information_schema.columns" in sql or "DROP VIEW" in sql for sql in statements)
    assert f'SHOW COLUMNS FROM {SCHEMA}."{TABLE}"' in statements
    assert (
        result == ModelAliasReconciliation(unchanged=1) if exists else result == ModelAliasReconciliation(published=1)
    )
