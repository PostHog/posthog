import typing
import datetime as dt
import functools
import collections
import collections.abc
from dataclasses import field, replace
from types import MappingProxyType

import pyarrow as pa
import pyarrow.compute

from posthog.dataclasses import frozen

from .json_type import JsonType

EPOCH = dt.datetime(1970, 1, 1, 0, 0, 0, tzinfo=dt.UTC)
EPOCH_SECONDS = pa.scalar(EPOCH, type=pa.timestamp("s", tz="UTC"))
EPOCH_MILLISECONDS = pa.scalar(EPOCH, type=pa.timestamp("ms", tz="UTC"))


def _noop_cast(arr: pa.Array) -> pa.Array:
    return arr


def _make_ensure_array(
    func: collections.abc.Callable[[pa.Array], pa.Array | pa.Scalar],
) -> collections.abc.Callable[[pa.Array], pa.Array]:
    """Wrap `func` with an assertion that returned value is an `pyarrow.Array`.

    `pyarrow.compute` functions usually return either array values or scalar values.
    However, we work exclusively with arrays and thus can expect that if we pass an
    array we'll get one back. But `pyarrow.compute` functions are not properly
    type-hinted to represent this.

    So, to help mypy understand this, we decorate `func` with an assertion to confirm we
    got an `pyarrow.Array` back.

    Naturally, this comes with the implicit, hereby made explicit, request that you
    review the pyarrow documentation to confirm that the used `pyarrow.compute` function
    actually returns an `pyarrow.Array` when passed one as input. Most of the time, this
    is the case, but I have not reviewed all of them, and new ones may be added over
    time.
    """

    @functools.wraps(func)
    def f(arr: pa.Array) -> pa.Array:
        result = func(arr)
        assert isinstance(result, pa.Array)
        return result

    return f


def seconds_since_epoch_to_timestamp_us(array: pa.Array) -> pa.Array:
    # A direct cast to microseconds interprets the input as microseconds, not epoch seconds.
    timestamp_seconds = array.cast(pa.int64()).cast(pa.timestamp("s", tz="UTC"))
    return timestamp_seconds.cast(pa.timestamp("us", tz="UTC"))


# Not offering this one as a default compatible type as it can result in data loss
# (truncation of the microsecond part). Leaving it up to specific destinations to decide
# whether to use it.
TIMESTAMP_MS_TO_SECONDS_SINCE_EPOCH = _make_ensure_array(
    functools.partial(pa.compute.seconds_between, EPOCH_MILLISECONDS)
)

TypeTupleToCastMapping = dict[tuple[pa.DataType, pa.DataType], collections.abc.Callable[[pa.Array], pa.Array]]

# I played around with the idea of making this a proper graph and then using DFS/BFS to
# find a path between two types. But that seemed too much complexity for our current
# requirements, so I tabled the idea for the time being. Leaving a comment here in case
# the higher complexity is warranted in the future.
COMPATIBLE_TYPES: TypeTupleToCastMapping = {
    (pa.timestamp("s", tz="UTC"), pa.int64()): _make_ensure_array(
        functools.partial(pa.compute.seconds_between, EPOCH_SECONDS)
    ),
    (pa.string(), JsonType()): _make_ensure_array(functools.partial(pa.compute.cast, target_type=JsonType())),
    # We assume this is a destination field created from a ClickHouse `DateTime` that
    # has  been updated to `DateTime64(3)`.
    # This would mean the field would have been created as a BigQuery 'INT64', but we
    # are now receiving a `pa.timestamp("ms", tz="UTC")`.
    # So, since `DateTime` is seconds since the EPOCH, we maintain that here.
    # This technically truncates the millisecond part of the value, but if it came from
    # a `DateTime` then we assume it is empty (as it would have been empty before).
    (pa.timestamp("ms", tz="UTC"), pa.int64()): TIMESTAMP_MS_TO_SECONDS_SINCE_EPOCH,
    (pa.timestamp("ms", tz="Etc/UTC"), pa.int64()): _make_ensure_array(
        functools.partial(pa.compute.seconds_between, pa.scalar(EPOCH, type=pa.timestamp("ms", tz="Etc/UTC")))
    ),
    (pa.string(), pa.json_()): lambda array: array.cast(pa.json_()),
}


def are_types_compatible(
    source: pa.DataType,
    target: pa.DataType,
    extra_compatible_types: TypeTupleToCastMapping | None = None,
) -> tuple[bool, collections.abc.Callable[[pa.Array], pa.Array] | None]:
    """Define whether a pair of Arrow data types are compatible.

    Compatible means we can cast source to target without or with an acceptably low loss
    of precision.

    These rules can be destination-dependent, so the `extra_compatible_types` argument
    can be used to pass new compatible types or overwrite existing ones.

    Arguments:
        source: Arrow data type we want to cast from.
        target: Arrow data type we want to cast to.
        extra_compatible_types: Additional casting rules.

    Returns:
        A tuple in which the first element is whether source can be casted to target,
        and the second element is a casting function when the first element is `True`,
        otherwise `None`.
    """
    if source == target:
        # Callers should be checking this, but just in case...
        return (True, _noop_cast)

    compatible_mapping = {**COMPATIBLE_TYPES, **(extra_compatible_types or {})}
    try:
        return (True, compatible_mapping[(source, target)])
    except KeyError:
        return (False, None)


class Field(typing.Protocol):
    """The table and its Arrow transformers do not need a vendor SDK's field type."""

    @property
    def name(self) -> str: ...

    @property
    def alias(self) -> str: ...

    @property
    def data_type(self) -> pa.DataType: ...

    @classmethod
    def from_arrow_field(cls, field: pa.Field) -> typing.Self: ...

    def to_arrow_field(self) -> pa.Field:
        return pa.field(self.name, self.data_type)

    def with_new_arrow_type(self, new_type: pa.DataType) -> typing.Self: ...


FieldType = typing.TypeVar("FieldType", bound=Field)


_BACKTICK_ESCAPES = str.maketrans({"\\": r"\\", "\n": r"\n", "\r": r"\r", "\t": r"\t", "\b": r"\b", "\f": r"\f"})


def quote_identifier(name: str, char: str) -> str:
    if char == '"':
        escaped = name.replace('"', '""')
    elif char == "`":
        if "`" in name:
            raise ValueError(f"BigQuery identifier {name!r} cannot contain a backtick")

        escaped = name.translate(_BACKTICK_ESCAPES)
    else:
        raise ValueError(f"Unsupported identifier quote: {char!r}")

    return f"{char}{escaped}{char}"


@frozen(kw_only=False, repr=False)
class TableBase:
    """Base class for `TableReference` and `Table`."""

    name: str
    parents: tuple[str, ...] = ()

    def __init__(self, name: str, parents: collections.abc.Iterable[str] = ()) -> None:
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "parents", tuple(parents))

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}: '{self.fully_qualified_name}'>"

    def __str__(self) -> str:
        return self.fully_qualified_name

    @property
    def fully_qualified_name(self) -> str:
        """Return this table's fully qualified name.

        This consists of the parents and name concatenated, separated by a ".".
        """
        if self.parents:
            return f"{'.'.join(self.parents)}.{self.name}"
        else:
            return self.name

    def quoted(self, char: str) -> str:
        if char == '"':
            return ".".join(quote_identifier(part, char) for part in (*self.parents, self.name))

        # GoogleSQL lets one backticked identifier span the whole table path.
        return quote_identifier(self.fully_qualified_name, char)


@frozen(kw_only=False, repr=False)
class TableReference(TableBase):
    """A reference to a `Table` by its fully qualified name."""

    def __init__(self, name: str, parents: collections.abc.Iterable[str] = ()) -> None:
        TableBase.__init__(self, name, parents)

    @classmethod
    def from_fully_qualified_name(
        cls: type[typing.Self], fully_qualified_name: str, *, separator: str = "."
    ) -> typing.Self:
        """Initialize a `TableReference` from a fully qualified name.

        A fully qualified name is a string of dot separated names. Only the last
        name is required, all parents can be omitted.
        """
        try:
            all_parents, name = fully_qualified_name.rsplit(sep=separator, maxsplit=1)
        except ValueError:
            return cls(name=fully_qualified_name)

        return cls(name=name, parents=all_parents.split("."))


@frozen(repr=False)
class Table(TableBase, typing.Generic[FieldType]):
    """A Table abstraction for batch exports.

    The intended use is to wrap the actual target table used in a destination with a
    common API for all batch exports to use.

    Moreover, this can also be derived from an arrow schema, to allow comparisons with
    tables derived from destination data.
    """

    fields: tuple[FieldType, ...]
    primary_key: tuple[str, ...] = ()
    version_key: tuple[str, ...] = ()

    _field_indices: collections.abc.Mapping[str, int] = field(init=False, repr=False, compare=False)

    def __init__(
        self,
        name: str,
        fields: collections.abc.Iterable[FieldType],
        parents: collections.abc.Iterable[str] = (),
        primary_key: collections.abc.Iterable[str] = (),
        version_key: collections.abc.Iterable[str] = (),
    ) -> None:
        TableBase.__init__(self, name, parents)

        ordered_fields = tuple(fields)
        object.__setattr__(self, "fields", ordered_fields)
        object.__setattr__(self, "primary_key", tuple(primary_key))
        object.__setattr__(self, "version_key", tuple(version_key))

        indices: dict[str, int] = {}
        for i, item in enumerate(ordered_fields):
            indices.setdefault(item.name, i)
            indices.setdefault(item.alias, i)

        object.__setattr__(self, "_field_indices", MappingProxyType(indices))

    @classmethod
    def from_arrow_schema_with_field_type(
        cls,
        schema: pa.Schema,
        field_type: type[FieldType],
        name: str,
        parents: collections.abc.Iterable[str] = (),
        primary_key: collections.abc.Iterable[str] = (),
        version_key: collections.abc.Iterable[str] = (),
    ) -> typing.Self:
        """Sub-classes should implement how to create a Table from an arrow schema.

        However, different sub-classes have different requirements, so we cannot have a
        signature that fits all.

        We offer this method as a way for sub-classes to figure out:
        * Their concrete Field implementation.
            * This should be known for concrete sub-classes.
            * Unfortunately, generic types are not available at runtime, so we need this
              to be passed as an argument, even if the class definition already displays
              the concrete Field type.
        * Obtain name and parents.
        * Set anything else that they wish to set.

        And then call this.
        """

        return cls(
            name=name,
            fields=(field_type.from_arrow_field(field) for field in schema),
            parents=parents,
            primary_key=primary_key,
            version_key=version_key,
        )

    def with_primary_key(self, primary_key: collections.abc.Iterable[str]) -> typing.Self:
        """These fields match incoming rows to existing rows during a merge."""
        return replace(self, primary_key=self._checked_keys(primary_key))

    def with_version_key(self, version_key: collections.abc.Iterable[str]) -> typing.Self:
        """These fields decide whether an incoming row replaces a matching row."""
        return replace(self, version_key=self._checked_keys(version_key))

    def _checked_keys(self, field_names: collections.abc.Iterable[str]) -> tuple[str, ...]:
        keys = (field_names,) if isinstance(field_names, str) else tuple(field_names)
        missing = tuple(name for name in keys if name not in self)

        if len(missing) == 1:
            raise ValueError(f"Field is not in this table: '{missing[0]}'")

        if missing:
            raise ValueError(f"Fields are not in this table: '{', '.join(missing)}'")

        return keys

    def __iter__(self) -> collections.abc.Iterator[FieldType]:
        """Iterate through this `Table`'s fields."""
        yield from self.fields

    def __reversed__(self) -> collections.abc.Iterator[FieldType]:
        """Iterate through this `Table`'s fields in reverse order."""
        yield from reversed(self.fields)

    def __len__(self) -> int:
        """Return the number of fields in this `Table`."""
        return len(self.fields)

    def __getitem__(self, key: int | str) -> FieldType:
        """Get a field from this `Table`.

        Raises:
            TypeError: On an unsupported key type.
            KeyError: If a `str` key doesn't exist.
            IndexError: If an `int` key is out of bounds.
        """
        if isinstance(key, int):
            return self.fields[key]
        elif isinstance(key, str):
            return self.fields[self._field_indices[key]]

        raise TypeError(f"unsupported key type: '{type(key)}'")

    def with_field(self, value: FieldType, *, index: int | None = None) -> typing.Self:
        if index is None:
            index = self._field_indices.get(value.name)

        if index is None:
            return replace(self, fields=(*self.fields, value))

        fields = list(self.fields)
        fields[index] = value

        return replace(self, fields=tuple(fields))

    def without_field(self, key: int | str) -> typing.Self:
        index = self._field_indices[key] if isinstance(key, str) else key

        fields = list(self.fields)
        del fields[index]

        return replace(self, fields=tuple(fields))

    def __contains__(self, field: FieldType | str) -> bool:
        """Check if this `Table` contains a field.

        Accepts both an object that implements `Field` and a `str`. The latter
        case being interpreted as the name of the field.
        """
        return field in self._field_indices if isinstance(field, str) else field in self.fields

    def is_mutable(self) -> bool:
        """Whether the destination can update rows by primary key."""
        return len(self.primary_key) > 0
