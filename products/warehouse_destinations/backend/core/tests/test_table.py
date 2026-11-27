import typing
import datetime as dt

import pytest

import pyarrow as pa

from products.warehouse_destinations.backend.core.json_type import JsonType
from products.warehouse_destinations.backend.core.table import Table, TableBase, TableReference, are_types_compatible


@pytest.mark.parametrize(
    "source,target,expected_compatible,value,expected_result",
    (
        (
            pa.timestamp("s", tz="UTC"),
            pa.int64(),
            True,
            pa.array(
                [dt.datetime(2025, 1, 1, tzinfo=dt.UTC), dt.datetime(2025, 1, 2, tzinfo=dt.UTC)],
                type=pa.timestamp("s", tz="UTC"),
            ),
            pa.array(
                [
                    dt.datetime(2025, 1, 1, tzinfo=dt.UTC).timestamp(),
                    dt.datetime(2025, 1, 2, tzinfo=dt.UTC).timestamp(),
                ],
                type=pa.int64(),
            ),
        ),
        (
            pa.timestamp("ms", tz="Etc/UTC"),
            pa.int64(),
            True,
            pa.array([12_345, None], type=pa.timestamp("ms", tz="Etc/UTC")),
            pa.array([12, None], type=pa.int64()),
        ),
        (
            pa.string(),
            JsonType(),
            True,
            pa.array(["{1: 1}", "{2: 2}"], type=pa.string()),
            pa.array(
                ["{1: 1}", "{2: 2}"],
                type=JsonType(),
            ),
        ),
        (
            pa.int32(),
            pa.int16(),
            False,
            None,
            None,
        ),
    ),
)
def test_are_types_compatible(
    source: pa.DataType,
    target: pa.DataType,
    expected_compatible: bool,
    value: pa.Array | None,
    expected_result: pa.Array | None,
):
    compatible, cast_func = are_types_compatible(source, target)

    assert compatible == expected_compatible

    if not compatible:
        assert cast_func is None

        return

    assert cast_func is not None
    assert value is not None

    result = cast_func(value)

    assert result == expected_result


@pytest.mark.parametrize(
    "name,parents,expected_fully_qualified_name",
    (
        ("test", ("parent",), "parent.test"),
        ("test", ("grandparent", "parent"), "grandparent.parent.test"),
        ("test", (), "test"),
    ),
)
def test_table_base_fully_qualified_name(name: str, parents: tuple[str, ...], expected_fully_qualified_name: str):
    t = TableBase(name, parents)
    assert t.fully_qualified_name == expected_fully_qualified_name == str(t)


@pytest.mark.parametrize(
    "name,parents,char,expected",
    [
        ("order items", ("test-project", "warehouse"), "`", "`test-project.warehouse.order items`"),
        ("events\\archive", (), "`", r"`events\\archive`"),
        ('order"items', ("test.schema",), '"', '"test.schema"."order""items"'),
    ],
)
def test_quote_table_reference(name: str, parents: tuple[str, ...], char: str, expected: str) -> None:
    assert TableReference(name, parents).quoted(char) == expected


def test_quote_table_rejects_an_embedded_backtick_in_a_parent() -> None:
    with pytest.raises(ValueError, match="backtick"):
        TableReference("events", ("project", "bad`dataset")).quoted("`")


def test_table_edits_preserve_the_original_sequence_and_keys():
    class TestField:
        def __init__(self, name: str, data_type: pa.DataType):
            self.name = name
            self.alias = name
            self.data_type = data_type

        @classmethod
        def from_arrow_field(cls, field: pa.Field) -> typing.Self:
            raise NotImplementedError()

        def to_arrow_field(cls) -> pa.Field:
            raise NotImplementedError()

        def with_new_arrow_type(self, new_type: pa.DataType) -> "TestField":
            raise NotImplementedError()

    class TestTable(Table):
        pass

    one = TestField(name="one", data_type=pa.string())
    two = TestField(name="two", data_type=pa.string())
    t = TestTable(
        "test",
        (
            one,
            two,
        ),
    )

    # __len__
    assert len(t) == 2

    # __getitem__
    assert t["one"] == t[0] == one
    assert t["two"] == t[1] == two

    # __contains__
    assert "one" in t
    assert "two" in t
    assert one in t
    assert two in t

    three = TestField(name="three", data_type=pa.string())

    assert "three" not in t
    assert three not in t

    extended = t.with_field(three)
    assert "three" not in t
    assert extended["three"] is three

    new_three = TestField(name="three", data_type=pa.int64())
    changed = extended.with_field(new_three)
    assert changed["three"] is changed[2] is new_three
    assert extended[2] is three

    assert list(reversed(changed.with_field(three, index=2))) == [three, two, one]

    assert list(changed.without_field("three").without_field(1)) == [one]
    assert list(changed) == [one, two, new_three]

    keyed = t.with_primary_key(["one"]).with_version_key(["two"])
    assert keyed.primary_key == ("one",)
    assert keyed.version_key == ("two",)
    assert t.primary_key == t.version_key == ()

    with pytest.raises(ValueError, match="missing"):
        keyed.with_version_key(["missing"])


@pytest.mark.parametrize(
    "fully_qualified_name,expected_name,expected_parents,",
    (
        ("parent.test", "test", ("parent",)),
        ("grandparent.parent.test", "test", ("grandparent", "parent")),
        ("test", "test", ()),
    ),
)
def test_table_reference_from_fully_qualified_name(
    fully_qualified_name: str, expected_name: str, expected_parents: tuple[str, ...]
):
    t = TableReference.from_fully_qualified_name(fully_qualified_name)
    assert t.name == expected_name
    assert t.parents == expected_parents


@pytest.mark.parametrize(
    "input,expected",
    [
        ([b'{"asdf": "\\udee5\\ud83e\\udee5\\ud83e"}'], [{"asdf": "????"}]),
        ([b'{"asdf": "\\"Hello\\" \\udfa2"}'], [{"asdf": '"Hello" ?'}]),
        ([b'{"asdf": "\n"}'], [{"asdf": "\n"}]),
        ([b'{"asdf": "\\n"}'], [{"asdf": "\n"}]),
        ([b'{"asdf": {\n\t"nested": 1\r\n}}'], [{"asdf": {"nested": 1}}]),
        (
            [b'{"finally": "a", "normal": "json", "thing": 1, "bool": false}'],
            [{"finally": "a", "normal": "json", "thing": 1, "bool": False}],
        ),
    ],
)
def test_json_type_as_py(input: list[bytes], expected: list[dict[str, object]]) -> None:
    array = pa.array(input).cast(JsonType())

    assert [scalar.as_py() for scalar in array] == expected
