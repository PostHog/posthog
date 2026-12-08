import datetime as dt

import pytest

import pyarrow as pa
from google.cloud import bigquery

from products.warehouse_destinations.backend.core.errors import ColumnTypeMappingError
from products.warehouse_destinations.backend.core.json_type import JsonType
from products.warehouse_destinations.backend.facade.destinations.bigquery import (
    BigQueryField,
    BigQueryTable,
    BigQueryTimePartitioning,
    hash_label_value,
)


@pytest.mark.parametrize(
    "pyrecords,expected_schema",
    [
        ([{"test": 1}], [bigquery.SchemaField("test", "INT64")]),
        ([{"test": "a string"}], [bigquery.SchemaField("test", "STRING")]),
        ([{"test": b"a bytes"}], [bigquery.SchemaField("test", "BYTES")]),
        ([{"test": 6.0}], [bigquery.SchemaField("test", "FLOAT64")]),
        ([{"test": True}], [bigquery.SchemaField("test", "BOOL")]),
        ([{"test": dt.datetime.now()}], [bigquery.SchemaField("test", "TIMESTAMP")]),
        ([{"test": dt.datetime.now(tz=dt.UTC)}], [bigquery.SchemaField("test", "TIMESTAMP")]),
        (
            [
                {
                    "test_int": 1,
                    "test_str": "a string",
                    "test_bytes": b"a bytes",
                    "test_float": 6.0,
                    "test_bool": False,
                    "test_timestamp": dt.datetime.now(),
                    "test_timestamptz": dt.datetime.now(tz=dt.UTC),
                }
            ],
            [
                bigquery.SchemaField("test_int", "INT64"),
                bigquery.SchemaField("test_str", "STRING"),
                bigquery.SchemaField("test_bytes", "BYTES"),
                bigquery.SchemaField("test_float", "FLOAT64"),
                bigquery.SchemaField("test_bool", "BOOL"),
                bigquery.SchemaField("test_timestamp", "TIMESTAMP"),
                bigquery.SchemaField("test_timestamptz", "TIMESTAMP"),
            ],
        ),
    ],
)
def test_field_resolves_to_bigquery_schema_field(pyrecords, expected_schema):
    """Test BigQuery schema fields generated with BigQueryField match expected."""
    record_batch = pa.RecordBatch.from_pylist(pyrecords)

    schema = []
    for column in record_batch.schema:
        field = BigQueryField.from_arrow_field(column)
        schema.append(field.to_destination_field())

    assert schema == expected_schema


def test_table_with_an_unmapped_field_defers_arrow_conversion() -> None:
    native = bigquery.Table.from_api_repr(
        {
            "tableReference": {"projectId": "project", "datasetId": "dataset", "tableId": "events"},
            "location": "europe-west1",
            "schema": {"fields": [{"name": "id", "type": "INT64"}, {"name": "location", "type": "GEOGRAPHY"}]},
        }
    )
    table = BigQueryTable.from_bigquery_table(native)

    assert table.location == "europe-west1"
    assert table["location"].bigquery_type.name == "GEOGRAPHY"
    assert table["id"].data_type == pa.int64()

    with pytest.raises(ValueError, match="GEOGRAPHY"):
        table["location"].to_arrow_field()


def test_native_record_preserves_child_order_and_decimal_parameters() -> None:
    native = bigquery.SchemaField(
        "line_items",
        "RECORD",
        mode="REPEATED",
        fields=[
            bigquery.SchemaField("sku", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("amount", "BIGNUMERIC", precision=50, scale=12),
            bigquery.SchemaField("quantity", "NUMERIC", precision=12, scale=0),
            bigquery.SchemaField("capacity", "NUMERIC", precision=12),
        ],
    )

    field = BigQueryField.from_destination_field(native)

    amount_type = field.fields[1].bigquery_type
    assert (amount_type.precision, amount_type.scale) == (50, 12)
    assert [child.name for child in field.fields if not child.to_arrow_field().nullable] == ["sku"]
    assert field.to_destination_field().to_api_repr() == native.to_api_repr()
    assert field.to_ddl_type() == (
        "ARRAY<STRUCT<`sku` STRING, `amount` BIGNUMERIC(50, 12), `quantity` NUMERIC(12, 0), `capacity` NUMERIC(12)>>"
    )


def test_hash_label_value_recognizes_labels_written_by_existing_syncs() -> None:
    assert (
        hash_label_value("Schema/With Odd Characters!")
        == "96f38b62d30a14a134ffe4e81f425b9385d9540f73aebc2b95a86f7ceb0ff4c"
    )


@pytest.mark.parametrize(
    "native,expected",
    [
        (bigquery.SchemaField("v", "INTEGER"), "INT64"),
        (bigquery.SchemaField("v", "FLOAT"), "FLOAT64"),
        (bigquery.SchemaField("v", "BOOLEAN"), "BOOL"),
        (bigquery.SchemaField("v", "STRING", mode="REPEATED"), "ARRAY<STRING>"),
        (bigquery.SchemaField("v", "RECORD", fields=(bigquery.SchemaField("a b", "INTEGER"),)), "STRUCT<`a b` INT64>"),
    ],
)
def test_field_renders_its_google_sql_type(native: bigquery.SchemaField, expected: str) -> None:
    assert BigQueryField.from_destination_field(native).to_ddl_type() == expected


def test_aligning_load_data_only_widens_fields_when_the_caller_applies_the_widening() -> None:
    target = BigQueryTable.from_bigquery_table(
        bigquery.Table(
            "proj.ds.events",
            schema=[
                bigquery.SchemaField("count", "INTEGER"),
                bigquery.SchemaField("id", "INTEGER"),
                bigquery.SchemaField("at", "TIMESTAMP"),
            ],
        )
    )
    instant = dt.datetime(2025, 1, 2, 3, 4)
    data = pa.table({"count": [1.5], "id": ["7"], "at": [instant], "new": ["keep"]})

    with pytest.raises(ValueError, match="count"):
        target.cast_for_load(data)

    (widened,) = target.get_widened_fields(data.schema)
    assert (widened.name, widened.to_ddl_type()) == ("count", "FLOAT64")
    assert target.with_field(widened).cast_for_load(data).to_pylist() == [
        {"count": 1.5, "id": 7, "at": instant.replace(tzinfo=dt.UTC), "new": "keep"}
    ]


@pytest.mark.parametrize("arrow_type", [JsonType(), pa.json_()])
def test_json_field_maps_to_bigquery_and_reads_back_with_legacy_scalar(arrow_type: pa.DataType) -> None:
    field = BigQueryField.from_arrow_field(pa.field("properties", arrow_type))
    assert field.to_destination_field() == bigquery.SchemaField("properties", "JSON")

    target = bigquery.Table("sample.dataset.events", schema=[field.to_destination_field()])
    table = BigQueryTable.from_bigquery_table(target)
    assert pa.scalar('{"a":1}', type=table["properties"].data_type).as_py() == {"a": 1}


@pytest.mark.parametrize(
    "native,expected",
    [
        ({"type": "DATE"}, pa.date32()),
        ({"type": "TIME"}, pa.time64("us")),
        ({"type": "DATETIME"}, pa.timestamp("us")),
        ({"type": "NUMERIC"}, pa.decimal128(38, 9)),
        ({"type": "DECIMAL", "precision": "18"}, pa.decimal128(18, 0)),
        ({"type": "BIGNUMERIC"}, pa.decimal256(76, 38)),
        ({"type": "BIGNUMERIC", "precision": "50", "scale": "12", "mode": "REPEATED"}, pa.list_(pa.decimal256(50, 12))),
        ({"type": "BIGDECIMAL", "precision": "30"}, pa.decimal256(30, 0)),
    ],
)
def test_native_field_maps_to_arrow(native: dict[str, str], expected: pa.DataType) -> None:
    field = BigQueryField.from_destination_field(bigquery.SchemaField.from_api_repr({"name": "value", **native}))
    assert field.to_arrow_field().type == expected


@pytest.mark.parametrize(
    "element,mode,bound_type,ddl",
    [
        ("DATE", "NULLABLE", pa.date32(), "RANGE<DATE>"),
        ("DATETIME", "REPEATED", pa.timestamp("us"), "ARRAY<RANGE<DATETIME>>"),
        ("TIMESTAMP", "REQUIRED", pa.timestamp("us", tz="UTC"), "RANGE<TIMESTAMP>"),
    ],
)
def test_native_range_preserves_its_bounds(element: str, mode: str, bound_type: pa.DataType, ddl: str) -> None:
    native = bigquery.SchemaField("period", "RANGE", mode=mode, range_element_type=element)
    field = BigQueryField.from_destination_field(native)

    bounds = pa.struct([("start", bound_type), ("end", bound_type)])
    assert field.to_arrow_field() == pa.field(
        "period", pa.list_(bounds) if mode == "REPEATED" else bounds, nullable=mode == "NULLABLE"
    )
    assert field.to_destination_field().to_api_repr() == native.to_api_repr()
    assert field.to_ddl_type() == ddl


@pytest.mark.parametrize(
    "arrow_type,name",
    [
        (pa.decimal128(18, 2), "NUMERIC"),
        (pa.decimal128(38, 18), "BIGNUMERIC"),
        (pa.decimal128(38, 0), "BIGNUMERIC"),
        (pa.decimal256(38, 9), "NUMERIC"),
        (pa.list_(pa.decimal256(76, 38)), "BIGNUMERIC"),
    ],
)
def test_arrow_decimal_preserves_its_declared_range_in_bigquery(arrow_type: pa.DataType, name: str) -> None:
    field = BigQueryField.from_arrow_field(pa.field("amount", arrow_type))
    native = field.to_destination_field()
    read_back = BigQueryField.from_destination_field(native).data_type

    if pa.types.is_list(arrow_type):
        assert native.mode == "REPEATED"
        assert pa.types.is_list(read_back)
        arrow_type = arrow_type.value_type
        read_back = read_back.value_type
    else:
        assert native.mode == "NULLABLE"

    assert pa.types.is_decimal(arrow_type)
    assert pa.types.is_decimal(read_back)
    assert (native.field_type, native.precision, native.scale) == (name, arrow_type.precision, arrow_type.scale)
    assert (read_back.precision, read_back.scale) == (arrow_type.precision, arrow_type.scale)


@pytest.mark.parametrize(
    "arrow_type", [pa.decimal256(39, 0), pa.decimal256(40, 39), pa.decimal128(5, -1), pa.decimal128(3, 4)]
)
def test_arrow_decimal_outside_bigquery_parameter_limits_is_rejected(arrow_type: pa.DataType) -> None:
    with pytest.raises(ColumnTypeMappingError, match="amount"):
        BigQueryField.from_arrow_field(pa.field("amount", arrow_type))


def test_staging_schema_can_diverge_without_changing_the_live_table() -> None:
    schema = pa.schema([("properties", pa.json_()), ("timestamp", pa.timestamp("us", tz="UTC"))])
    live = BigQueryTable.from_arrow_schema(schema, "project", "dataset", "events", (), ())
    assert live.location is None
    staging = live.with_field(
        live["properties"].with_new_arrow_type(pa.string()).with_alias("payload")
    ).with_version_key("timestamp")

    assert staging["payload"] is staging["properties"]
    assert staging["properties"].data_type == pa.string()
    assert staging.version_key == ("timestamp",)
    assert "payload" not in live
    assert isinstance(live["properties"].data_type, JsonType)
    assert live.version_key == ()

    hourly = BigQueryTimePartitioning(granularity="HOUR", field="timestamp")
    assert staging.with_time_partitioning(hourly).time_partitioning == hourly
    assert staging.with_time_partitioning(None).time_partitioning is None

    assert live.time_partitioning == BigQueryTimePartitioning(granularity="DAY", field="timestamp")
    assert staging.time_partitioning == live.time_partitioning
