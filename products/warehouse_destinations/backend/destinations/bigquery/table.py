import typing
import hashlib
import datetime as dt
import functools
import collections.abc
from dataclasses import KW_ONLY, field, replace
from types import MappingProxyType

import pyarrow as pa
import pyarrow.compute as pc
from google.cloud import bigquery

from posthog.dataclasses import frozen

from ...core.errors import ColumnTypeMappingError
from ...core.json_type import JsonType
from ...core.table import Table
from ...facade.api import quote_identifier

BigQueryTypeName = typing.Literal[
    "JSON",
    "STRING",
    "INT64",
    "BOOL",
    "BOOLEAN",  # Alias of 'BOOL'
    "FLOAT64",
    "FLOAT",  # Undocumented alias of 'FLOAT64'
    "BYTES",
    "DATE",
    "TIME",
    "DATETIME",
    "TIMESTAMP",
    "INTERVAL",
    "GEOGRAPHY",
    "NUMERIC",
    "DECIMAL",
    "BIGNUMERIC",
    "BIGDECIMAL",
    "RECORD",
    "STRUCT",
    "RANGE",
    "FOREIGN",
    # The next 'INT'-like that follow are aliases of 'INT64'
    # Don't ask me why they need 6 of them.
    "INT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "TINYINT",
    "BYTEINT",
]


_SQL_TYPE_NAMES: dict[BigQueryTypeName, BigQueryTypeName] = {
    "INTEGER": "INT64",
    "INT": "INT64",
    "SMALLINT": "INT64",
    "BIGINT": "INT64",
    "TINYINT": "INT64",
    "BYTEINT": "INT64",
    "FLOAT": "FLOAT64",
    "BOOLEAN": "BOOL",
    "RECORD": "STRUCT",
    "DECIMAL": "NUMERIC",
    "BIGDECIMAL": "BIGNUMERIC",
}

# Only these scalar types participate in implicit Parquet load casts. Having an Arrow representation alone
# does not make an arbitrary input safe to cast to a decimal, JSON, or a repeated field.
_LOAD_CAST_TYPES: dict[BigQueryTypeName, pa.DataType] = {
    "INT64": pa.int64(),
    "FLOAT64": pa.float64(),
    "BOOL": pa.bool_(),
    "STRING": pa.string(),
    "DATE": pa.date32(),
    "TIME": pa.time64("us"),
    "DATETIME": pa.timestamp("us"),
    # BigQuery stores TIMESTAMP as an instant with microsecond precision, regardless of the reader's timezone.
    "TIMESTAMP": pa.timestamp("us", tz="UTC"),
}


def hash_label_value(value: str) -> str:
    # BigQuery allows 63 lowercase characters in a label value. A SHA-256 hex digest is one character longer.
    return hashlib.sha256(value.encode()).hexdigest()[:63]


def drop_null_columns(data: pa.Table) -> pa.Table:
    """Defer a null-typed column until a later chunk supplies its type.

    An append load can add missing columns. It cannot change a type that Parquet autodetect
    guessed from a previous chunk with no values.
    """
    keep = [i for i, field in enumerate(data.schema) if not pa.types.is_null(field.type)]
    return data if len(keep) == data.num_columns else data.select(keep)


@frozen(kw_only=False)
class BigQueryType:
    name: BigQueryTypeName
    _: KW_ONLY
    repeated: bool = False
    precision: int | None = None
    scale: int | None = None
    range_element_type: typing.Literal["DATE", "DATETIME", "TIMESTAMP"] | None = None

    def __post_init__(self) -> None:
        if self.name == "RANGE" and self.range_element_type not in ("DATE", "DATETIME", "TIMESTAMP"):
            raise ValueError(
                f"RANGE requires a DATE, DATETIME or TIMESTAMP element type, got {self.range_element_type!r}"
            )
        if self.name != "RANGE" and self.range_element_type is not None:
            raise ValueError(f"Only RANGE accepts a range element type, got {self.name!r}")

    @property
    def sql_name(self) -> BigQueryTypeName:
        return _SQL_TYPE_NAMES.get(self.name, self.name)


def bigquery_type_to_data_type(type: BigQueryType) -> pa.DataType:
    """Mapping of `BigQueryType` to corresponding `pa.DataType`."""
    match type.sql_name:
        case name if name in _LOAD_CAST_TYPES:
            base_type: pa.DataType = _LOAD_CAST_TYPES[name]
        case "RANGE" if type.range_element_type is not None:
            bound_type = _LOAD_CAST_TYPES[type.range_element_type]
            base_type = pa.struct([("start", bound_type), ("end", bound_type)])
        case "JSON":
            base_type = JsonType()
        case "NUMERIC":
            if type.precision is None:
                base_type = pa.decimal128(38, 9)
            else:
                base_type = pa.decimal128(type.precision, type.scale if type.scale is not None else 0)
        case "BIGNUMERIC":
            if type.precision is None:
                base_type = pa.decimal256(76, 38)
            else:
                base_type = pa.decimal256(type.precision, type.scale if type.scale is not None else 0)
        case "BYTES":
            base_type = pa.binary()
        case _:
            raise ValueError(f"Unsupported type: '{type.name}'")

    if type.repeated is True:
        return pa.list_(base_type)
    else:
        return base_type


def data_type_to_bigquery_type(data_type: pa.DataType) -> BigQueryType:
    """Mapping of `pa.DataType` to corresponding `BigQueryType`."""
    if pa.types.is_list(data_type) and (
        pa.types.is_string(data_type.value_type) or pa.types.is_decimal(data_type.value_type)
    ):
        return replace(data_type_to_bigquery_type(data_type.value_type), repeated=True)

    bq_type: BigQueryTypeName
    if pa.types.is_decimal(data_type):
        precision, scale = data_type.precision, data_type.scale
        integer_digits = precision - scale
        if 0 <= scale <= 9 and 0 <= integer_digits <= 29:
            bq_type = "NUMERIC"
        elif 0 <= scale <= 38 and 0 <= integer_digits <= 38:
            bq_type = "BIGNUMERIC"
        else:
            raise ValueError(f"No parameterized BigQuery decimal can represent '{data_type}'")

        return BigQueryType(bq_type, precision=precision, scale=scale)

    if pa.types.is_string(data_type):
        bq_type = "STRING"
    elif isinstance(data_type, (JsonType, pa.JsonType)):
        bq_type = "JSON"

    elif pa.types.is_binary(data_type):
        bq_type = "BYTES"

    elif pa.types.is_signed_integer(data_type) or pa.types.is_unsigned_integer(data_type):
        # The latter comparison is hoping we don't overflow, but BigQuery doesn't have an uint64 type.
        bq_type = "INT64"

    elif pa.types.is_floating(data_type):
        bq_type = "FLOAT64"

    elif pa.types.is_boolean(data_type):
        bq_type = "BOOL"

    elif pa.types.is_timestamp(data_type):
        bq_type = "TIMESTAMP"

    else:
        raise ValueError(f"Unsupported type '{data_type}'")

    return BigQueryType(name=bq_type)


@frozen(kw_only=False, slots=False)
class BigQueryField:
    """A field of a BigQueryTable."""

    name: str
    type: BigQueryType
    nullable: bool
    alias: str = field(default="", kw_only=True)
    fields: tuple["BigQueryField", ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        if not self.alias:
            object.__setattr__(self, "alias", self.name)
        object.__setattr__(self, "fields", tuple(self.fields))

    @property
    def bigquery_type(self) -> BigQueryType:
        return self.type

    def __str__(self) -> str:
        return self.name

    def to_ddl_type(self) -> str:
        name = self.type.sql_name
        if name == "STRUCT":
            children = ", ".join(f"{quote_identifier(f.name)} {f.to_ddl_type()}" for f in self.fields)
            declaration = f"STRUCT<{children}>"
        elif name in ("NUMERIC", "BIGNUMERIC") and self.type.precision is not None:
            parameters = f"{self.type.precision:d}"
            if self.type.scale is not None:
                parameters += f", {self.type.scale:d}"
            declaration = f"{name}({parameters})"
        elif name == "RANGE":
            declaration = f"RANGE<{self.type.range_element_type}>"
        elif name in (
            "BOOL",
            "BYTES",
            "DATE",
            "DATETIME",
            "FLOAT64",
            "GEOGRAPHY",
            "INT64",
            "INTERVAL",
            "JSON",
            "NUMERIC",
            "BIGNUMERIC",
            "STRING",
            "TIME",
            "TIMESTAMP",
        ):
            declaration = name
        else:
            raise ValueError(f"Cannot render a GoogleSQL column type for {name!r}")

        return f"ARRAY<{declaration}>" if self.type.repeated else declaration

    def to_arrow_field(self) -> pa.Field:
        return pa.field(self.name, self.data_type, nullable=self.nullable)

    @functools.cached_property
    def data_type(self) -> pa.DataType:
        # A table can have native fields with no Arrow mapping. Reading its schema and labels must still work.
        return bigquery_type_to_data_type(self.bigquery_type)

    @classmethod
    def from_arrow_field(cls, field: pa.Field) -> typing.Self:
        try:
            type = data_type_to_bigquery_type(field.type)
        except ValueError as err:
            raise ColumnTypeMappingError("BigQuery", field.name, field.type) from err
        return cls(field.name, type, nullable=field.nullable)

    @classmethod
    def from_parquet_field(cls, field: pa.Field) -> typing.Self:
        """Parquet inference distinguishes civil time from an absolute timestamp; the explicit export schema uses UTC."""
        if pa.types.is_null(field.type) or pa.types.is_large_string(field.type):
            inferred = BigQueryType("STRING")
        elif pa.types.is_date(field.type):
            inferred = BigQueryType("DATE")
        elif pa.types.is_time(field.type):
            inferred = BigQueryType("TIME")
        elif pa.types.is_timestamp(field.type) and field.type.tz is None:
            inferred = BigQueryType("DATETIME")
        else:
            return cls.from_arrow_field(field)

        return cls(field.name, inferred, nullable=field.nullable)

    def _matches_parquet_scalar_type(self, incoming: pa.Field) -> bool:
        if pa.types.is_null(incoming.type):
            return False

        try:
            inferred = self.from_parquet_field(incoming).type
        except ColumnTypeMappingError:
            return False

        return not inferred.repeated and inferred.sql_name == self.type.sql_name

    @classmethod
    def from_destination_field(cls, field: bigquery.SchemaField) -> typing.Self:
        type_name = typing.cast(BigQueryTypeName, field.field_type)
        range_element = field.range_element_type

        return cls(
            field.name,
            BigQueryType(
                type_name,
                repeated=field.mode == "REPEATED",
                precision=field.precision,
                scale=field.scale,
                range_element_type=range_element.element_type if range_element is not None else None,
            ),
            nullable=field.mode == "NULLABLE",
            fields=tuple(cls.from_destination_field(child) for child in field.fields),
        )

    def to_destination_field(self) -> bigquery.SchemaField:
        bq_type = self.bigquery_type
        schema: dict[str, object] = {"name": self.name, "type": bq_type.name, "mode": self.mode}

        if self.fields:
            schema["fields"] = [child.to_destination_field().to_api_repr() for child in self.fields]

        if bq_type.precision is not None:
            schema["precision"] = bq_type.precision
        if bq_type.scale is not None:
            schema["scale"] = bq_type.scale
        if bq_type.range_element_type is not None:
            schema["rangeElementType"] = {"type": bq_type.range_element_type}

        return bigquery.SchemaField.from_api_repr(schema)

    def with_alias(self, alias: str) -> typing.Self:
        return replace(self, alias=alias)

    def with_new_arrow_type(self, new_type: pa.DataType) -> "BigQueryField":
        return BigQueryField(self.name, data_type_to_bigquery_type(new_type), self.nullable, alias=self.alias)

    @property
    def mode(self) -> typing.Literal["REPEATED", "NULLABLE", "REQUIRED"]:
        if self.bigquery_type.repeated:
            return "REPEATED"
        elif self.nullable:
            return "NULLABLE"
        else:
            return "REQUIRED"


@frozen
class BigQueryTimePartitioning:
    granularity: typing.Literal["HOUR", "DAY", "MONTH", "YEAR"] = "DAY"
    field: str | None = None
    expiration_ms: int | None = None
    require_partition_filter: bool | None = None


class BigQueryColumnCastError(ValueError):
    def __init__(self, field: BigQueryField) -> None:
        self.field = field
        super().__init__(f"Column {field.name} cannot be converted to {field.type.sql_name}")


@frozen(repr=False)
class BigQueryTable(Table[BigQueryField]):
    """A table in BigQuery."""

    expires: dt.datetime | None = None
    labels: collections.abc.Mapping[str, str] = field(default_factory=dict, hash=False)
    location: str | None = None
    time_partitioning: BigQueryTimePartitioning | None = None

    def __init__(
        self,
        name: str,
        fields: collections.abc.Iterable[BigQueryField],
        parents: tuple[str, ...] = (),
        primary_key: collections.abc.Iterable[str] = (),
        version_key: collections.abc.Iterable[str] = (),
        time_partitioning: BigQueryTimePartitioning | None = None,
        expires: dt.datetime | None = None,
        *,
        labels: collections.abc.Mapping[str, str] | None = None,
        location: str | None = None,
    ) -> None:
        Table.__init__(self, name, fields, parents, primary_key, version_key)

        object.__setattr__(self, "expires", expires)
        object.__setattr__(self, "labels", MappingProxyType(dict(labels or {})))
        object.__setattr__(self, "location", location)
        object.__setattr__(self, "time_partitioning", time_partitioning)

    def with_time_partitioning(self, time_partitioning: BigQueryTimePartitioning | None) -> typing.Self:
        return replace(self, time_partitioning=time_partitioning)

    def get_widened_fields(self, schema: pa.Schema) -> tuple[BigQueryField, ...]:
        # Widen only for incoming floats. In particular, keep exact decimal inputs out of FLOAT64.
        return tuple(
            replace(field, type=BigQueryType("FLOAT64"))
            for field in self
            if not field.type.repeated
            and field.type.sql_name in ("INT64", "NUMERIC")
            and (index := schema.get_field_index(field.name)) >= 0
            and pa.types.is_floating(schema.field(index).type)
        )

    def cast_for_load(self, data: pa.Table) -> pa.Table:
        for target_field in self:
            index = data.schema.get_field_index(target_field.name)
            target_type = _LOAD_CAST_TYPES.get(target_field.type.sql_name)
            if index < 0 or target_field.type.repeated or target_type is None:
                continue

            if target_field._matches_parquet_scalar_type(data.schema.field(index)):
                continue

            column = data.column(index)
            try:
                cast = pc.cast(column, target_type)
                # Arrow's safe cast treats every nonzero number as true. Require a lossless round trip for BOOL.
                if target_type == pa.bool_() and not column.equals(pc.cast(cast, column.type)):
                    raise BigQueryColumnCastError(target_field)
            except pa.ArrowException as err:
                raise BigQueryColumnCastError(target_field) from err

            data = data.set_column(index, pa.field(target_field.name, target_type), cast)

        return data

    @classmethod
    def from_bigquery_table(
        cls,
        table: bigquery.Table,
        primary_key: collections.abc.Iterable[str] = (),
        version_key: collections.abc.Iterable[str] = (),
    ) -> typing.Self:
        name = table.table_id
        parents = (table.project, table.dataset_id)
        fields = tuple(BigQueryField.from_destination_field(field) for field in table.schema)
        expires = table.expires

        time_partitioning = None
        if (native := table.time_partitioning) is not None:
            time_partitioning = BigQueryTimePartitioning(
                granularity=native.type_,
                field=native.field,
                expiration_ms=native.expiration_ms,
                require_partition_filter=native.to_api_repr().get("requirePartitionFilter"),
            )

        return cls(
            name,
            fields,
            parents,
            primary_key,
            version_key,
            time_partitioning=time_partitioning,
            expires=expires,
            labels=table.labels,
            location=table.location,
        )

    @classmethod
    def from_arrow_schema(
        cls,
        schema: pa.Schema,
        project_id: str,
        dataset_id: str,
        table_id: str,
        primary_key: collections.abc.Iterable[str],
        version_key: collections.abc.Iterable[str],
    ) -> typing.Self:
        # TODO: Choosing which column and granularity to use as partitioning should be a configuration parameter.
        # 'timestamp' is used for backwards compatibility.
        partitioning = BigQueryTimePartitioning(field="timestamp") if "timestamp" in schema.names else None
        return cls(
            table_id,
            (BigQueryField.from_arrow_field(field) for field in schema),
            (project_id, dataset_id),
            primary_key,
            version_key,
            time_partitioning=partitioning,
        )

    @property
    def project_id(self) -> str:
        return self.parents[0]

    @property
    def dataset_id(self) -> str:
        return self.parents[1]
