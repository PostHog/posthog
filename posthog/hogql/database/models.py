import re
import datetime
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Optional, Self, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field as PydanticField,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from posthog.hogql.base import Expr
from posthog.hogql.constants import HogQLQuerySettings
from posthog.hogql.errors import NotImplementedError, ResolutionError

# Import Workload at module level for Pydantic (needed at runtime)
from posthog.clickhouse.workload import Workload

if TYPE_CHECKING:
    from posthog.hogql.ast import JoinExpr, LazyJoinType, SelectQuery, Type
    from posthog.hogql.base import ConstantType
    from posthog.hogql.context import HogQLContext


# Trim pydantic's default per-node pickle state to just __dict__ and rebuild the bookkeeping on load.
# This improves performance by 20-40%
def _slim_pickle_getstate(model: BaseModel) -> dict[Any, Any]:
    if model.__pydantic_extra__ is None and model.__pydantic_private__ is None:
        return cast("dict[Any, Any]", model.__dict__)
    return BaseModel.__getstate__(model)


def _slim_pickle_setstate(model: BaseModel, state: dict[Any, Any]) -> None:
    if "__pydantic_fields_set__" in state:  # pydantic's full state — restore verbatim
        BaseModel.__setstate__(model, state)
        return
    object.__setattr__(model, "__dict__", state)
    object.__setattr__(model, "__pydantic_fields_set__", set(state))
    object.__setattr__(model, "__pydantic_extra__", None)
    object.__setattr__(model, "__pydantic_private__", None)


class FieldOrTable(BaseModel):
    hidden: bool = False
    # Optional human/agent-facing description of this table or column. Surfaced through the
    # `system.information_schema` tables so agents can discover and disambiguate the schema.
    description: Optional[str] = None

    def __getstate__(self) -> dict[Any, Any]:
        return _slim_pickle_getstate(self)

    def __setstate__(self, state: dict[Any, Any]) -> None:
        _slim_pickle_setstate(self, state)


class DatabaseField(FieldOrTable):
    """
    Base class for a field in a database table.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    array: Optional[bool] = None
    nullable: Optional[bool] = None

    def is_nullable(self) -> bool:
        return not not self.nullable

    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import UnknownType

        return UnknownType()

    def default_value(self) -> Any:
        return 0


class IntegerDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import IntegerType

        return IntegerType(nullable=self.is_nullable())


class FloatDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import FloatType

        return FloatType(nullable=self.is_nullable())


class DecimalDatabaseField(DatabaseField):
    scale: Optional[int] = None

    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import DecimalType

        return DecimalType(nullable=self.is_nullable())


_CLICKHOUSE_DECIMAL_TYPE = re.compile(
    r"(?:Nullable\()?Decimal(?P<bits>32|64|128|256)?\(\s*(?P<first>\d+)\s*(?:,\s*(?P<second>\d+)\s*)?\)\)?",
    re.IGNORECASE,
)


def clickhouse_decimal_scale(clickhouse_type: str) -> int | None:
    match = _CLICKHOUSE_DECIMAL_TYPE.fullmatch(clickhouse_type.strip())
    if match is None:
        return None
    if match["bits"] is not None:
        return None if match["second"] is not None else int(match["first"])
    return int(match["second"] or 0)


class StringDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import StringType

        return StringType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        return ""


class UnknownDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import UnknownType

        return UnknownType(nullable=self.is_nullable())


class StringJSONDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import StringJSONType

        return StringJSONType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        return ""


class MapStringDatabaseField(StringJSONDatabaseField):
    """A physical ClickHouse `Map(String, String)` column presented like a JSON blob.

    Behaves as JSON for resolution, lowering, and property-group routing (suffix-keyed maps such as logs
    `attributes_map_str`), but a key with no precomputed column is read via a native Map subscript instead of
    JSONExtract — which ClickHouse rejects on a Map. See `clickhouse_property_resolution._substitute_value_read`.
    """


class StructDatabaseField(DatabaseField):
    fields: dict[str, "DatabaseField"] = PydanticField(default_factory=dict)

    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import TupleType

        return TupleType(
            nullable=self.is_nullable(),
            item_types=[field.get_constant_type() for field in self.fields.values()],
            field_names=list(self.fields.keys()),
        )


class StringArrayDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import StringArrayType

        return StringArrayType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        return ""


class FloatArrayDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import ArrayType, FloatType

        return ArrayType(nullable=self.is_nullable(), item_type=FloatType(nullable=False))

    def default_value(self) -> Any:
        return ""


class IntegerArrayDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import ArrayType, IntegerType

        return ArrayType(nullable=self.is_nullable(), item_type=IntegerType(nullable=False))

    def default_value(self) -> Any:
        return ""


class DateTimeArrayDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import ArrayType, DateTimeType

        return ArrayType(nullable=self.is_nullable(), item_type=DateTimeType(nullable=False))

    def default_value(self) -> Any:
        return ""


class DateDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import DateType

        return DateType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        return datetime.date.fromtimestamp(0)


class DateTimeDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import DateTimeType

        return DateTimeType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        return datetime.datetime.fromtimestamp(0)


class BooleanDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import BooleanType

        return BooleanType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        return False


class UUIDDatabaseField(DatabaseField):
    def get_constant_type(self) -> "ConstantType":
        from posthog.hogql.ast import UUIDType

        return UUIDType(nullable=self.is_nullable())

    def default_value(self) -> Any:
        # A `UUID` rather than its string form, so an empty `SelectQuery` prints a UUID-typed
        # literal that still compares against a real UUID column.
        return UUID("00000000-0000-0000-0000-000000000000")


class ExpressionField(DatabaseField):
    expr: Expr
    # Pushes the parent table type to the scope when resolving any child fields
    isolate_scope: Optional[bool] = None


class FieldTraverser(FieldOrTable):
    model_config = ConfigDict(extra="forbid")

    chain: list[str | int]


class Table(FieldOrTable):
    name: str | None = None
    fields: dict[str, FieldOrTable]
    top_level_settings: Optional[HogQLQuerySettings] = None
    # When True, queries reading this table don't send HogQL's default
    # `max_bytes_before_external_group_by=0`, so the ClickHouse user profile's spill thresholds apply.
    inherit_profile_spill: bool = False
    # When True, a persons join from this table applies personIdPushdown when the modifier is unset.
    person_id_pushdown_default: bool = False
    workload: Optional[Workload] = None
    # `FieldTraverser` keys that `SELECT *` returns. Each one makes every `SELECT *` on the table run its join.
    asterisk_traversers: list[str] = []
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _check_asterisk_traversers(self) -> Self:
        for key in self.asterisk_traversers:
            field_ = self.fields.get(key)
            if not isinstance(field_, FieldTraverser) or str(field_.chain[-1]) != key:
                raise ValueError(
                    f"asterisk_traversers: {key!r} must be a FieldTraverser to a column also named {key!r}, "
                    "because HogQL names a traversed column after its target"
                )
        return self

    def has_field(self, name: str | int) -> bool:
        return str(name) in self.fields

    def get_field(self, name: str | int) -> FieldOrTable:
        name = str(name)
        if self.has_field(name):
            return self.fields[name]
        raise Exception(f'Field "{name}" not found on table {self.__class__.__name__}')

    def to_printed_clickhouse(self, context: "HogQLContext") -> str:
        raise NotImplementedError("Table.to_printed_clickhouse not overridden")

    def to_printed_hogql(self) -> str:
        raise NotImplementedError("Table.to_printed_hogql not overridden")

    def get_predicates(self, context: Optional["HogQLContext"] = None) -> list[Expr]:
        """Predicates the printer ANDs onto every scan of this table.

        `context` lets a table shape them per query — a predicate referencing another table has to
        know whether that table is in this caller's schema, since access control may have removed it.
        """
        return []

    def avoid_asterisk_fields(self) -> list[str]:
        return []

    def get_asterisk(self):
        if isinstance(self, FunctionCallTable):
            fields_to_avoid = self.avoid_asterisk_fields()
        else:
            fields_to_avoid = [*self.avoid_asterisk_fields(), "team_id"]

        asterisk: dict[str, FieldOrTable] = {}
        for key, field_ in self.fields.items():
            if key in fields_to_avoid:
                continue
            if isinstance(field_, FieldTraverser) and key in self.asterisk_traversers:
                asterisk[key] = field_
            elif isinstance(field_, Table) or isinstance(field_, LazyJoin) or isinstance(field_, FieldTraverser):
                pass  # ignore virtual tables and columns for now
            elif isinstance(field_, DatabaseField):
                if not field_.hidden:  # Skip over hidden field
                    asterisk[key] = field_
            else:
                raise ResolutionError(f"Unknown field type {type(field_).__name__} for asterisk")
        return asterisk


class EventsRetentionTable(Table):
    """A table of events or of rows derived from events, which the team's events retention applies to.

    The ClickHouse printer floors every scan of a subclass at `events_retention_field > now() - retention`, so
    derived rows cannot outlive the events they came from.
    """

    events_retention_field: str


_CI_INDEX_CACHE_KEY = "_case_insensitive_index_cache"
_COPY_ON_WRITE_KEY = "_children_copy_on_write"
_copy_on_write_lock = threading.RLock()
LAZY_TABLE_KEY = "_lazy_table"
# Reentrant: a warehouse table's loader can read another lazy table.
_lazy_table_lock = threading.RLock()
# Set by posthog.hogql.database.database, which owns the restricted unpickler.
_lazy_table_blob_loader: Optional[Callable[[int], list["FieldOrTable"]]] = None
_pickle_keeps_lazy_tables = threading.local()


@contextmanager
def keep_tables_lazy_when_pickling() -> Iterator[None]:
    """Pickle catalog nodes with their lazy slots instead of loading their tables. Only for the catalog template."""
    _pickle_keeps_lazy_tables.active = True
    try:
        yield
    finally:
        _pickle_keeps_lazy_tables.active = False


def set_lazy_table_blob_loader(loader: Callable[[int], list["FieldOrTable"]]) -> None:
    global _lazy_table_blob_loader
    _lazy_table_blob_loader = loader


class LazyTableGroup:
    """The tables of one catalog that must load together, because they share objects. One per group per catalog
    copy, so every node of the group gets the same objects an eagerly built catalog would have held, loaded once.

    A group loads from a blob of the built-in catalog template, or from a loader that builds its tables, such as a
    warehouse table's definition. Only blob groups can be pickled."""

    __slots__ = ("blob_index", "loader", "tables")

    def __init__(
        self, blob_index: Optional[int] = None, loader: Optional[Callable[[], list["FieldOrTable"]]] = None
    ) -> None:
        assert (blob_index is None) != (loader is None)
        self.blob_index = blob_index
        self.loader = loader
        self.tables: Optional[list[FieldOrTable]] = None

    def __getstate__(self) -> Optional[int]:
        if self.blob_index is None:
            raise TypeError("a lazy table group built by a loader cannot be pickled")
        return self.blob_index

    def __setstate__(self, blob_index: int) -> None:
        self.blob_index = blob_index
        self.loader = None
        self.tables = None

    def load(self) -> list["FieldOrTable"]:
        # Called with _lazy_table_lock held.
        if self.tables is None:
            if self.loader is not None:
                self.tables = self.loader()
                self.loader = None
            else:
                assert _lazy_table_blob_loader is not None, "lazy catalog tables need a registered blob loader"
                assert self.blob_index is not None
                self.tables = _lazy_table_blob_loader(self.blob_index)
        return self.tables


class LazyTableSlot:
    """Stands in for `TableNode.table` until something reads it.

    `join_targets` lists the slot table's lazy joins that pruning could remove, as the pristine table holds them: the
    target's name, and whether the join names its table by string rather than holding the table. Joins pruning always
    keeps (a helper function table, a table without a string name) are left out. It lets the catalog decide whether
    pruning would change the table without loading it. `is_helper_function_table` lets pruning keep a helper function
    table, such as `numbers`, without loading it either."""

    __slots__ = ("group", "index", "is_helper_function_table", "join_targets")

    def __init__(
        self,
        group: LazyTableGroup,
        index: int,
        join_targets: tuple[tuple[str, bool], ...],
        is_helper_function_table: bool = False,
    ) -> None:
        self.group = group
        self.index = index
        self.join_targets = join_targets
        self.is_helper_function_table = is_helper_function_table

    def load(self) -> "FieldOrTable":
        with _lazy_table_lock:
            return self.group.load()[self.index]

    def loaded_table(self) -> Optional["FieldOrTable"]:
        """The table if its group has loaded, without loading it."""
        tables = self.group.tables
        return tables[self.index] if tables is not None else None


class TableNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Literal["root"] | str = "root"  # Default to root for ease of use
    table: FieldOrTable | None = None
    children: dict[str, "TableNode"] = {}
    # When True, the table is reachable by the resolver (so other tables can reference it
    # via subqueries) but is omitted from the SQL editor schema and autocomplete lists.
    hidden: bool = False
    # When True, this node may be reached by a case-insensitive name match (used for Snowflake,
    # which stores identifiers uppercase but resolves unquoted names case-insensitively). Only
    # opt-in nodes participate in the fallback, so ClickHouse/event tables stay exact-match.
    case_insensitive: bool = False

    def __getstate__(self) -> dict[Any, Any]:
        # A pickled lazy slot names a blob of this process, so a node leaving the template loads its table first.
        if not getattr(_pickle_keeps_lazy_tables, "active", False):
            self._materialize_table()
        return _slim_pickle_getstate(self)

    def __setstate__(self, state: dict[Any, Any]) -> None:
        _slim_pickle_setstate(self, state)

    # A catalog node can hold its table lazily: `__dict__` then has a LazyTableSlot under LAZY_TABLE_KEY and no
    # "table" key, so reading `table` lands in __getattr__, which loads it. Everything that reads a model's whole
    # `__dict__` (copies, pickling, dumps, equality, repr) loads it first, so pydantic never sees the gap.
    def __getattr__(self, name: str) -> Any:
        # A "table" key means another thread loaded the table after this read missed it.
        if name == "table" and (LAZY_TABLE_KEY in self.__dict__ or "table" in self.__dict__):
            return self._materialize_table()
        return super().__getattr__(name)  # type: ignore[misc]

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "table" and LAZY_TABLE_KEY in self.__dict__:
            with _lazy_table_lock:
                if LAZY_TABLE_KEY in self.__dict__:
                    self._replace_lazy_slot(value)
                    return
        super().__setattr__(name, value)

    def _materialize_table(self) -> Optional[FieldOrTable]:
        if LAZY_TABLE_KEY not in self.__dict__:
            return self.__dict__["table"]
        with _lazy_table_lock:
            slot = self.__dict__.get(LAZY_TABLE_KEY)
            if slot is not None:
                self._replace_lazy_slot(slot.load())
            return self.__dict__["table"]

    def _replace_lazy_slot(self, table: Optional[FieldOrTable]) -> None:
        # Called with _lazy_table_lock held. The slot holds `table`'s place in __dict__, so the node ends up with the
        # key order, and the set fields, of a node that held its table from the start.
        object.__setattr__(
            self,
            "__dict__",
            {
                ("table" if key == LAZY_TABLE_KEY else key): (table if key == LAZY_TABLE_KEY else value)
                for key, value in self.__dict__.items()
            },
        )
        self.__pydantic_fields_set__.discard(LAZY_TABLE_KEY)
        self.__pydantic_fields_set__.add("table")

    def set_lazy_table(self, slot: LazyTableSlot) -> None:
        """Hold `slot` in place of the table, which loads on first read. Only on a node that holds no table."""
        with _lazy_table_lock:
            if self.has_table():
                raise ValueError(f"`{self.name}` already holds a table")
            object.__setattr__(
                self,
                "__dict__",
                {
                    (LAZY_TABLE_KEY if key == "table" else key): (slot if key == "table" else value)
                    for key, value in self.__dict__.items()
                },
            )

    def has_table(self) -> bool:
        """Whether this node holds a table, without loading a lazy one."""
        if LAZY_TABLE_KEY in self.__dict__:
            return True
        return self.__dict__["table"] is not None

    def lazy_join_targets(self) -> Optional[tuple[tuple[str, bool], ...]]:
        """The lazy joins of a table that has not loaded yet, as LazyTableSlot describes them, or None once it has."""
        slot = self.__dict__.get(LAZY_TABLE_KEY)
        return slot.join_targets if slot is not None and slot.group.tables is None else None

    def lazy_is_helper_function_table(self) -> Optional[bool]:
        """Whether the table this node has not read yet is a helper function table, or None once the node holds it."""
        slot = self.__dict__.get(LAZY_TABLE_KEY)
        return slot.is_helper_function_table if slot is not None else None

    def __copy__(self) -> Self:
        self._materialize_table()
        return super().__copy__()

    def __deepcopy__(self, memo: Optional[dict[int, Any]] = None) -> Self:
        self._materialize_table()
        return super().__deepcopy__(memo)

    def __eq__(self, other: Any) -> bool:
        self._materialize_table()
        if isinstance(other, TableNode):
            other._materialize_table()
        return super().__eq__(other)

    def __repr_args__(self) -> Any:
        self._materialize_table()
        return super().__repr_args__()

    def __iter__(self) -> Any:
        self._materialize_table()
        return super().__iter__()

    # A return annotation would replace the model's serialization schema.
    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        self._materialize_table()
        return handler(self)

    def _take_table_of(self, other: "TableNode") -> None:
        """Hold the table `other` holds. A table that has not loaded stays lazy: both nodes share its slot, and load
        the same object."""
        with _lazy_table_lock:
            other_slot = other.__dict__.get(LAZY_TABLE_KEY)
            if other_slot is None:
                self.table = other.__dict__["table"]
                return
            if LAZY_TABLE_KEY in self.__dict__:
                self.__dict__[LAZY_TABLE_KEY] = other_slot
            else:
                self.__dict__["table"] = None  # set_lazy_table replaces an empty table
                self.set_lazy_table(other_slot)

    def same_table_as(self, other: "TableNode") -> bool:
        """Whether both nodes hold the same table object, without loading either."""
        mine, theirs = self._table_identity(), other._table_identity()
        return mine is not None and mine == theirs

    def _table_identity(self) -> Optional[tuple[int, ...]]:
        slot = self.__dict__.get(LAZY_TABLE_KEY)
        if slot is None:
            table = self.__dict__["table"]
            return None if table is None else (id(table),)
        loaded = slot.loaded_table()
        if loaded is not None:
            return (id(loaded),)
        return (id(slot.group), slot.index, -1)

    def get(self) -> FieldOrTable:
        """
        Evaluates and returns the table currently associated with this node.
        Raises `ResolutionError` if the table is not set.
        """
        if self.table is None:
            raise ResolutionError(f"Table is not set at `{self.name}`")

        return self.table

    def _case_insensitive_index(self) -> dict[str, "TableNode"]:
        # Kept in self.__dict__ instead of a pydantic PrivateAttr: a private attr would slow
        # catalog pickling for every node (see _slim_pickle_getstate). Rebuilt when `children`
        # is a different dict or length; add_child covers same-name replacement, which those
        # checks miss. Survives pickling intact. Concurrent builds compute the same index, so
        # races are harmless.
        cache: Optional[tuple[dict[str, TableNode], int, dict[str, TableNode]]] = self.__dict__.get(_CI_INDEX_CACHE_KEY)
        if cache is None or cache[0] is not self.children or cache[1] != len(self.children):
            index: dict[str, TableNode] = {}
            for key, node in self.children.items():
                if node.case_insensitive:
                    # On duplicate lowercased names the first child in iteration order wins.
                    index.setdefault(key.lower(), node)
            cache = (self.children, len(self.children), index)
            object.__setattr__(self, _CI_INDEX_CACHE_KEY, cache)
        return cache[2]

    def _match_child(self, name: str) -> Optional["TableNode"]:
        child = self.children.get(name)
        if child is not None:
            return child
        # Fall back to a case-insensitive match, but only to children that opt in — keeps
        # ClickHouse/event tables exact-match while letting Snowflake schemas/tables resolve
        # the way Snowflake itself does (unquoted identifiers fold case).
        return self._case_insensitive_index().get(name.lower())

    # NOTE: This only returns True if the path we pass in
    # is a valid path to a child table - not just any path.
    def has_child(self, path: list[str]) -> bool:
        if len(path) == 0:
            return self.has_table()

        first, *rest_of_path = path
        child = self._match_child(first)
        if child is None:
            return False

        return child.has_child(rest_of_path)

    def get_child(self, path: list[str]) -> "TableNode":
        if len(path) == 0:
            return self

        first, *rest_of_path = path
        child = self._match_child(first)
        if child is None:
            raise ResolutionError(f"Unknown table `{first}`.")

        return child.get_child(rest_of_path)

    def copy_children_on_write(self) -> None:
        """Make add_child on this node and every node below it swap in a new `children` dict instead of changing it,
        for a catalog that concurrent queries share. A query that registers a table at resolution time, or a deferred
        graft that merges into a nested node, then cannot break another query that is iterating the tree. Set after
        the build, which adds a child per table and would otherwise copy a dict each time. Children added later
        inherit it."""
        nodes = [self]
        while nodes:
            node = nodes.pop()
            object.__setattr__(node, _COPY_ON_WRITE_KEY, True)
            nodes.extend(node.children.values())

    def add_child(
        self,
        child: "TableNode",
        *,
        table_conflict_mode: Literal["override", "ignore"] = "ignore",
        children_conflict_mode: Literal["override", "merge", "ignore"] = "merge",
    ):
        if not self.__dict__.get(_COPY_ON_WRITE_KEY):
            self._add_child(
                child, table_conflict_mode=table_conflict_mode, children_conflict_mode=children_conflict_mode
            )
            return
        # Marked before it becomes reachable, so later writes into the new subtree are copy-on-write too.
        child.copy_children_on_write()
        # Reentrant: a merge into an existing child calls add_child on that child.
        with _copy_on_write_lock:
            self.__dict__.pop(_CI_INDEX_CACHE_KEY, None)
            existing = self.children.get(child.name)
            if existing is not None:
                if children_conflict_mode == "merge":
                    # Leaves this node's dict alone: the child's own dicts are copy-on-write.
                    existing.merge_with(
                        child, table_conflict_mode=table_conflict_mode, children_conflict_mode=children_conflict_mode
                    )
                    return
                if children_conflict_mode == "ignore":
                    return
            # The copy is complete before it is swapped in, so no reader can iterate it while it changes.
            children = dict(self.children)
            children[child.name] = child
            object.__setattr__(self, "children", children)

    def _add_child(
        self,
        child: "TableNode",
        *,
        table_conflict_mode: Literal["override", "ignore"],
        children_conflict_mode: Literal["override", "merge", "ignore"],
    ):
        # A same-name replacement changes neither the `children` dict nor its length, so the
        # lookup cache cannot detect it. Drop the cache here.
        self.__dict__.pop(_CI_INDEX_CACHE_KEY, None)
        # If there's a conflict, we act according to the conflict modes
        if child.name in self.children:
            if children_conflict_mode == "override":
                self.children[child.name] = child
            elif children_conflict_mode == "merge":
                self.children[child.name].merge_with(
                    child, table_conflict_mode=table_conflict_mode, children_conflict_mode=children_conflict_mode
                )
            elif children_conflict_mode == "ignore":
                pass

            return

        self.children[child.name] = child

    def merge_with(
        self,
        other: "TableNode",
        *,
        table_conflict_mode: Literal["override", "ignore"] = "ignore",
        children_conflict_mode: Literal["override", "merge", "ignore"] = "merge",
    ) -> None:
        if other.has_table() and (not self.has_table() or table_conflict_mode == "override"):
            self._take_table_of(other)

        for child in other.children.values():
            self.add_child(
                child, table_conflict_mode=table_conflict_mode, children_conflict_mode=children_conflict_mode
            )

    def resolve_all_table_names(self) -> list[str]:
        names: list[str] = []

        if self.has_table():
            names.append(self.name)

        for child in self.children.values():
            child_names = child.resolve_all_table_names()

            # The root node should NOT include itself in the names
            if self.name == "root":
                names.extend(child_names)
            else:
                names.extend([f"{self.name}.{x}" for x in child_names])

        return names

    def resolve_visible_table_names(self) -> list[str]:
        """Same as `resolve_all_table_names` but skips nodes marked `hidden=True`.

        Use this for surfaces aimed at users (SQL editor schema sidebar, autocomplete,
        access-control allowlists). The resolver itself should keep using
        `resolve_all_table_names` so that hidden tables remain reachable via
        subqueries — they're just kept out of the catalog.
        """
        names: list[str] = []

        if self.has_table() and not self.hidden:
            names.append(self.name)

        for child in self.children.values():
            if child.hidden:
                continue
            child_names = child.resolve_visible_table_names()

            if self.name == "root":
                names.extend(child_names)
            else:
                names.extend([f"{self.name}.{x}" for x in child_names])

        return names

    @staticmethod
    def create_nested_for_chain(
        chain: list[str], table: "Table | LazyTableSlot", *, case_insensitive: bool = False
    ) -> "TableNode":
        assert len(chain) > 0

        # Create a deeply nested table node structure
        start: TableNode = TableNode(name=chain[0], case_insensitive=case_insensitive)
        current: TableNode = start
        for name in chain[1:]:
            child = TableNode(name=name, case_insensitive=case_insensitive)
            current.add_child(child)
            current = child

        # Add the table at the end
        if isinstance(table, LazyTableSlot):
            current.set_lazy_table(table)
        else:
            current.table = table

        return start


class LazyJoin(FieldOrTable):
    model_config = ConfigDict(extra="forbid")

    # A lazy join is described entirely as plain, serializable data: a `resolver` tag naming a
    # join recipe in the registry, plus JSON-able `resolver_params` for anything the recipe
    # needs at resolution time. Keeping the LazyJoin free of closures is what makes the whole
    # Database serializable and cacheable.
    resolver: str
    resolver_params: dict[str, Any] = PydanticField(default_factory=dict)
    join_table: Table | str
    from_field: list[str | int]
    to_field: Optional[list[str | int]] = None
    # The other fields of the source table that the resolver's ON clause reads. A lazy source table returns only the
    # fields a query asks for, so lazy table resolution asks for these too.
    extra_from_fields: list[list[str | int]] = PydanticField(default_factory=list)

    def resolve_table(self, context: "HogQLContext") -> Table:
        if isinstance(self.join_table, Table):
            return self.join_table

        if context.database is None:
            raise ResolutionError("Database is not set")

        return context.database.get_table(self.join_table)

    def resolve_join_to_add(
        self, join_to_add: "LazyJoinToAdd", context: "HogQLContext", node: "SelectQuery"
    ) -> "JoinExpr":
        from posthog.hogql.database.lazy_join_registry import get_lazy_join_resolver  # noqa: PLC0415 — circular import

        return get_lazy_join_resolver(self.resolver)(join_to_add, context, node)


class LazyTable(Table):
    """
    A table that is replaced with a subquery returned from `lazy_select(requested_fields: Dict[name, chain], modifiers: HogQLQueryModifiers, node: SelectQuery)`
    """

    model_config = ConfigDict(extra="forbid")

    def lazy_select(
        self,
        table_to_add: "LazyTableToAdd",
        context: "HogQLContext",
        node: "SelectQuery",
    ) -> Any:
        raise NotImplementedError("LazyTable.lazy_select not overridden")

    def held_join_conjuncts(self, join: "JoinExpr") -> list[Any]:
        """The conjuncts of the join's constraint that this table holds an unresolved copy of."""
        return []

    def take_join_filter(self, join: "JoinExpr") -> None:
        """Removes the resolved predicates that this table already carries from the join's constraint."""
        return None


@dataclass(frozen=False)
class LazyTableToAdd:
    lazy_table: LazyTable
    fields_accessed: dict[str, list[str | int]] = field(default_factory=dict)
    # The names in `fields_accessed` whose column holds what `toJSONString` of the chain returns, so that the outer
    # read does not serialize it again. Lazy table resolution adds them only for `EventsWithFlagCallsTable`.
    json_text_fields: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class UnexpandedScan:
    """The FROM entry of a lazy table before lazy table resolution replaced it with a subquery.

    A join that hangs off the table copies the query's filters into a subquery that reads the table again, and this
    holds what that subquery needs. `types` are the table types that the query's fields name for the scan.
    """

    join: "JoinExpr"
    types: tuple["Type", ...]


@dataclass(frozen=False)
class LazyJoinToAdd:
    from_table: str
    to_table: str
    lazy_join: LazyJoin
    lazy_join_type: "LazyJoinType"
    fields_accessed: dict[str, list[str | int]] = field(default_factory=dict)
    # Set when the table that the join starts from is a lazy table whose scan the join can read again.
    from_scan: Optional[UnexpandedScan] = None


class VirtualTable(Table):
    """
    A nested table that reuses the parent for storage. E.g. events.person.* fields with PoE enabled.
    """

    model_config = ConfigDict(extra="forbid")


class FunctionCallTable(Table):
    """
    A table that returns a function call, e.g. numbers(...) or s3(...). The team_id guard is NOT added for these.
    """

    name: str
    requires_args: bool = True
    min_args: Optional[int] = None
    max_args: Optional[int] = None


class CTETable(Table):
    def get_asterisk(self):
        return {key: field_ for key, field_ in self.fields.items() if isinstance(field_, DatabaseField)}


class DANGEROUS_NoTeamIdCheckTable(Table):
    """Don't use this other than referencing tables that contain no user data"""

    pass


class SavedQuery(Table):
    """
    A table that returns a subquery, e.g. my_saved_query -> (SELECT * FROM some_saved_table). The team_id guard is NOT added for the overall subquery
    """

    id: str
    query: str
    name: str

    # Currently only storing metadata related to the managed viewset, but we can expand this in the future
    # to store any arbitrary data on this that can then be used to check what a specific saved query is about
    metadata: dict[str, Any] = {}

    # Note: redundancy for safety. This validation is used in the data model already
    def to_printed_clickhouse(self, context):
        from products.data_modeling.backend.facade.models import validate_saved_query_name

        validate_saved_query_name(self.name)
        return self.name

    def to_printed_hogql(self):
        from products.data_modeling.backend.facade.models import validate_saved_query_name

        validate_saved_query_name(self.name)
        return self.name
