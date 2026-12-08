from types import SimpleNamespace
from typing import Any, cast

import pytest

from django.test import override_settings

import pyarrow as pa
from parameterized import parameterized

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.masking import (
    ambiguous_masked_columns,
    mask_table_columns,
    mask_table_if_configured,
    mask_value,
    protected_masked_columns,
)
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException


class TestMaskValue:
    @parameterized.expand(
        [
            ("same_team_same_value", (1, "a@example.com"), (1, "a@example.com"), True),
            ("other_team", (1, "a@example.com"), (2, "a@example.com"), False),
            ("other_value", (1, "a@example.com"), (1, "b@example.com"), False),
        ]
    )
    def test_digest_equality(self, _name: str, left: tuple[int, str], right: tuple[int, str], equal: bool) -> None:
        assert (mask_value(*left) == mask_value(*right)) is equal

    def test_null_stays_null(self) -> None:
        assert mask_value(1, None) is None

    def test_digest_depends_on_the_server_secret(self) -> None:
        with override_settings(WAREHOUSE_COLUMN_MASKING_KEY="a" * 32):
            first = mask_value(1, "secret")
        with override_settings(WAREHOUSE_COLUMN_MASKING_KEY="b" * 32):
            second = mask_value(1, "secret")
        assert first != second

    @parameterized.expand(
        [
            ("no_key", "", False, False),
            ("short_key", "k" * 31, False, False),
            ("secret_key", "k" * 32, False, True),
            ("no_key_in_development", "", True, True),
        ]
    )
    def test_key_checks(self, _name: str, key: str, debug: bool, masks: bool) -> None:
        with override_settings(WAREHOUSE_COLUMN_MASKING_KEY=key, DEBUG=debug, TEST=False):
            if masks:
                assert mask_value(1, "secret") is not None
            else:
                with pytest.raises(NonRetryableException):
                    mask_value(1, "secret")


class TestProtectedMaskedColumns:
    @parameterized.expand(
        [
            ("key_and_cursor", ["a", "b", "c"], ["a", "b", None], ["a", "b"]),
            ("folds_case_before_matching", ["ID", "Email"], ["id"], ["id"]),
            ("unset", None, ["id"], []),
        ]
    )
    def test_protected(
        self, _name: str, masked: list[str] | None, protected: list[str | None], expected: list[str]
    ) -> None:
        assert protected_masked_columns(masked, protected) == expected


class TestAmbiguousMaskedColumns:
    @parameterized.expand(
        [
            ("collision", ["Email"], ["email", "Email", "id"], ["Email"]),
            ("no_collision", ["email"], ["email", "id", "name"], []),
        ]
    )
    def test_ambiguous(self, _name: str, masked: list[str], source_columns: list[str], expected: list[str]) -> None:
        assert ambiguous_masked_columns(masked, source_columns) == expected


class TestMaskTableColumns:
    def _table(self) -> pa.Table:
        return pa.table({"id": [1, 2], "email": ["a@example.com", None], "visits": [7, 8]})

    def test_masks_listed_columns_as_strings_and_leaves_the_rest(self) -> None:
        # "Visits" is the source casing of a column the pipeline already normalized.
        table = mask_table_columns(self._table(), ["email", "Visits"], team_id=3)

        assert table.column("email").to_pylist() == [mask_value(3, "a@example.com"), None]
        assert table.column("visits").to_pylist() == [mask_value(3, 7), mask_value(3, 8)]
        assert table.schema.field("visits").type == pa.string()
        assert table.column("id").to_pylist() == [1, 2]


def _schema(masked: list[str], **fields: Any) -> Any:
    return SimpleNamespace(
        masked_columns=masked,
        team_id=3,
        **{
            "incremental_field": None,
            "should_use_incremental_field": False,
            "is_cdc": False,
            "partitioning_keys": None,
            "partitioning_keys_override": None,
            **fields,
        },
    )


_RESOURCE = cast(
    Any,
    SimpleNamespace(
        primary_keys=["id"],
        partition_keys=["created_at"],
        replace_scope=SimpleNamespace(column="_file_name"),
    ),
)


class TestMaskTableIfConfigured:
    @pytest.mark.parametrize(
        "masked,source_column_names,schema_fields",
        [
            pytest.param(["id"], ["id", "email"], {}, id="mask_on_a_key_resolved_at_sync_time"),
            pytest.param(["created_at"], ["id", "created_at"], {}, id="mask_on_a_source_partition_key"),
            pytest.param(["_file_name"], ["id", "_file_name"], {}, id="mask_on_the_row_replacement_column"),
            pytest.param(["Email"], ["id", "Email", "email"], {}, id="source_column_added_with_a_colliding_name"),
            pytest.param(
                ["updated_at"],
                ["id", "updated_at"],
                {"incremental_field": "updated_at", "should_use_incremental_field": True},
                id="mask_on_the_cursor",
            ),
            pytest.param(["region"], ["id", "region"], {"partitioning_keys": ["region"]}, id="mask_on_a_partition_key"),
            pytest.param(
                ["region"],
                ["id", "region"],
                {"partitioning_keys_override": ["region"]},
                id="mask_on_a_partition_key_override",
            ),
        ],
    )
    async def test_fails_the_sync(
        self, masked: list[str], source_column_names: list[str], schema_fields: dict[str, Any]
    ) -> None:
        with pytest.raises(NonRetryableException):
            await mask_table_if_configured(
                pa.table({"id": [1]}), _schema(masked, **schema_fields), _RESOURCE, source_column_names
            )

    async def test_a_full_refresh_table_masks_the_cursor_of_its_earlier_sync_method(self) -> None:
        schema = _schema(["updated_at"], incremental_field="updated_at")

        masked = await mask_table_if_configured(
            pa.table({"id": [1], "updated_at": ["2026-01-01"]}), schema, _RESOURCE, ["id", "updated_at"]
        )

        assert masked.column("updated_at").to_pylist() == [mask_value(3, "2026-01-01")]

    async def test_masks_aliased_storage_column_via_column_source_names(self) -> None:
        schema = _schema(["email"])

        masked = await mask_table_if_configured(
            pa.table({"id": [1], "_email": ["alice@example.com"]}),
            schema,
            _RESOURCE,
            ["id", "Email"],
            column_source_names={"id": "id", "_email": "Email"},
        )

        assert masked.column("_email").to_pylist() == [mask_value(3, "alice@example.com")]

    async def test_fails_the_sync_when_extra_protected_column_is_masked(self) -> None:
        with pytest.raises(NonRetryableException):
            await mask_table_if_configured(
                pa.table({"id": [1], "currency": ["usd"]}),
                _schema(["currency"]),
                _RESOURCE,
                ["id", "currency"],
                extra_protected_columns=("currency",),
            )
