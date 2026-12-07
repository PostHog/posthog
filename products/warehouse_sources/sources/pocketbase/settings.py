from products.warehouse_sources.sources.sdk import frozen

# The server caps `perPage` at 1,000 (`MaxPerPage` in tools/search/provider.go). A smaller page keeps a
# page of rows with large JSON or editor fields to a response the server answers quickly.
PAGE_SIZE = 500
COLLECTIONS_PAGE_SIZE = 200
# (connect, read). `vendor_retry` shares one deadline across its tries, so five tries stay inside the
# 5 minute request budget.
REQUEST_TIMEOUT = (10, 60)
# Credential validation runs while the user waits in the wizard, so it fails fast.
VALIDATION_TIMEOUT = 20.0

# Collection types that store their own records. A view collection runs its SQL query on each page
# and has no stable key to page by, so it is not listed.
SYNCABLE_COLLECTION_TYPES = frozenset({"base", "auth"})
# Field types whose value PocketBase stores in its `2006-01-02 15:04:05.000Z` date layout.
DATE_FIELD_TYPES = frozenset({"date", "autodate"})
JSON_FIELD_TYPES = frozenset({"json", "geoPoint"})
# Never selected: password hashes, and any field that the collection marks as hidden.
SECRET_FIELD_TYPES = frozenset({"password"})


@frozen
class PocketBaseField:
    name: str
    type: str
    hidden: bool = False
    required: bool = False
    # Autodate options: set when a record is created, and when it is updated.
    on_create: bool = False
    on_update: bool = False

    @property
    def selectable(self) -> bool:
        return not self.hidden and self.type not in SECRET_FIELD_TYPES


@frozen
class PocketBaseCollection:
    name: str
    type: str
    fields: tuple[PocketBaseField, ...]

    @property
    def selectable_fields(self) -> tuple[PocketBaseField, ...]:
        return tuple(field for field in self.fields if field.selectable)

    @property
    def incremental_fields(self) -> tuple[str, ...]:
        """Autodate fields. PocketBase sets them on the server, so a filter on one finds every change."""
        return tuple(field.name for field in self.selectable_fields if field.type == "autodate")

    @property
    def partition_field(self) -> str | None:
        """An autodate field set only on create, so a row never moves to another partition."""
        candidates = [
            field.name
            for field in self.selectable_fields
            if field.type == "autodate" and field.on_create and not field.on_update
        ]
        if "created" in candidates:
            return "created"
        return candidates[0] if candidates else None
