"""Conversions between the types that the source methods use and the contract models of the `source.*` actions.

The worker calls the `*_to_contract` functions on what a source returns. The web process calls the
`*_from_contract` functions on what the worker answers, so a view gets the type that the in-process call gives.
"""

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any, cast

from products.warehouse_sources.backend.connector_gateway.contract import (
    IncrementalField as ContractIncrementalField,
    IntegrationAccount as ContractIntegrationAccount,
    JsonObject,
    PreviewResourceResult,
    SourceSchema as ContractSourceSchema,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.types import IncrementalField, IncrementalFieldType


def schema_to_contract(schema: SourceSchema) -> ContractSourceSchema:
    values = {field.name: getattr(schema, field.name) for field in dataclasses.fields(SourceSchema)}
    values["incremental_fields"] = [
        ContractIncrementalField.model_validate({key: _plain(value) for key, value in field.items()})
        for field in schema.incremental_fields
    ]
    values["schema_metadata"] = None if schema.schema_metadata is None else to_json_object(schema.schema_metadata)
    return ContractSourceSchema.model_validate(values)


def schema_from_contract(schema: ContractSourceSchema) -> SourceSchema:
    values = {name: getattr(schema, name) for name in ContractSourceSchema.model_fields}
    values["incremental_fields"] = [_incremental_field_from_contract(field) for field in schema.incremental_fields]
    values["columns"] = [tuple(column) for column in schema.columns]
    values["foreign_keys"] = [tuple(key) for key in schema.foreign_keys]
    values["schema_metadata"] = None if schema.schema_metadata is None else dict(schema.schema_metadata)
    return SourceSchema(**values)


def accounts_to_contract(accounts: Sequence[IntegrationAccount]) -> list[ContractIntegrationAccount]:
    return [ContractIntegrationAccount.model_validate(dataclasses.asdict(account)) for account in accounts]


def accounts_from_contract(accounts: Sequence[ContractIntegrationAccount]) -> list[IntegrationAccount]:
    return [
        IntegrationAccount(**{name: getattr(account, name) for name in account.model_fields}) for account in accounts
    ]


def preview_to_contract(result: PreviewResult) -> PreviewResourceResult:
    return PreviewResourceResult(
        rows=[to_json_object(row) for row in result.rows],
        row_count=result.row_count,
        columns=[{str(key): str(value) for key, value in column.items()} for column in result.columns],
        error=result.error,
    )


def preview_from_contract(result: PreviewResourceResult) -> PreviewResult:
    return PreviewResult(
        rows=[dict(row) for row in result.rows],
        row_count=result.row_count,
        columns=[dict(column) for column in result.columns],
        error=result.error,
    )


def to_json_object(value: Mapping[str, Any]) -> JsonObject:
    """A mapping of plain JSON. A value of another type becomes its text, as the API would show it."""
    return {str(key): _plain(item) for key, item in value.items()}


def _incremental_field_from_contract(field: ContractIncrementalField) -> IncrementalField:
    values: dict[str, Any] = field.model_dump(exclude_none=True)
    values["type"] = IncrementalFieldType(values["type"])
    values["field_type"] = IncrementalFieldType(values["field_type"])
    return cast(IncrementalField, values)


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        # An enum member of `str` is a `str`, and the model keeps the member. Its value is the plain text.
        return str(getattr(value, "value", value))
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_plain(item) for item in value]
    return str(value)
