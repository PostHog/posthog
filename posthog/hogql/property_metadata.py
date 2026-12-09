"""Property-definition metadata for HogQL property-type resolution.

`PropertyMetadata` is the plain data bundle the engine consumes; `load_property_metadata` is its
Django-side loader. The ORM reads stay behind the function call (the `Database.create_for`
pattern), so this module imports without booting Django (no settings or app registry).
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, cast

from posthog.hogql.property_access_types import RestrictedProperty

from posthog.clickhouse.materialized_column_types import (
    MATERIALIZATION_VALID_TABLES,
    MaterializedColumn,
    TablesWithMaterializedColumns,
)
from posthog.property_columns import PropertyName, TableColumn

if TYPE_CHECKING:
    from posthog.hogql.context import HogQLContext

    from posthog.models.user import User

MaterializedColumnsByTable = Mapping[
    TablesWithMaterializedColumns, Mapping[tuple[PropertyName, TableColumn], MaterializedColumn]
]


def _no_materialized_columns() -> MaterializedColumnsByTable:
    return {}


def get_restricted_query_properties(*, team_id: int, user: "User") -> set[RestrictedProperty] | None:
    """Load restricted property names for HogQL.

    Return None when the user cannot access the project or when the SDK cannot supply a complete exclusion list,
    so callers can refuse the query.
    """
    from products.authorization.backend.facade import api as authorization  # noqa: PLC0415
    from products.authorization.backend.facade.contracts import Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415
    from products.event_definitions.backend.models import PropertyDefinition  # noqa: PLC0415

    properties = authorization.list_objects(
        resource=Resource(type=ResourceType.PROPERTY_VALUES, project_id=team_id),
        action=Action.QUERY,
        subject=Subject(user_id=user.pk),
    )
    if not properties.complete or not properties.excluded:
        return None
    return {
        RestrictedProperty(name=name, property_type=property_type, group_type_index=group_type_index)
        for name, property_type, group_type_index in PropertyDefinition.objects.filter(
            pk__in=properties.ids
        ).values_list("name", "type", "group_type_index")
    }


@dataclass(frozen=True)
class PropertyMetadata:
    """Property-definition types for the properties a query touches, plus the enabled
    materialized-column registry.

    Property values are `{"type": <PropertyType value>}` dicts, plus a `"dmat"` key when a READY
    materialized-column slot backs an event property. Group keys are `"{group_type_index}_{name}"`.
    `materialized_columns` is a loader for the instance-wide enabled-column registry (keyed by
    table name then `(property_name, table_column)`), memoized per bundle by the Django-side
    builder. It MUST stay lazy: it is invoked only on the first lookup against a
    materialization-valid table, so queries that never resolve a property (SELECT 1, logs/spans
    attribute reads, bare-blob selects) never touch the registry — assertNumQueries and
    query_log-ordering tests depend on those compiles issuing zero registry queries.
    """

    event_properties: dict[str, dict[str, str | None]] = field(default_factory=dict)
    person_properties: dict[str, dict[str, str | None]] = field(default_factory=dict)
    group_properties: dict[str, dict[str, str | None]] = field(default_factory=dict)
    materialized_columns: Callable[[], MaterializedColumnsByTable] = _no_materialized_columns

    def materialized_column(self, table_name: str, table_column: str, property_name: str) -> MaterializedColumn | None:
        if table_name not in MATERIALIZATION_VALID_TABLES:
            return None
        columns = self.materialized_columns().get(cast(TablesWithMaterializedColumns, table_name))
        if columns is None:
            return None
        return columns.get((property_name, cast(TableColumn, table_column)))


def load_property_metadata(
    context: "HogQLContext",
    *,
    event_property_names: set[str],
    person_property_names: set[str],
    group_property_names: dict[int, set[str]],
) -> PropertyMetadata:
    """Fetch property-definition types for the given property names from Postgres.

    Sets `context.team` when only `team_id` was provided. Callers keep the result on
    `context.property_metadata` so downstream transforms read it without touching the ORM.
    """
    # Deferred: this function is the Django boundary of property-type resolution — keeping the ORM
    # imports behind the call is what lets the module (and its importers) load without django.setup().
    from django.db import models  # noqa: PLC0415
    from django.db.models.functions.comparison import Coalesce  # noqa: PLC0415

    from posthog.clickhouse.materialized_columns import (  # noqa: PLC0415
        DMAT_STRING_COLUMN_NAME_PREFIX,
        get_enabled_materialized_columns_by_table,
    )
    from posthog.models import Team
    from posthog.models.materialized_column_slots import (  # noqa: PLC0415
        MaterializedColumnSlot,
        MaterializedColumnSlotState,
    )

    from products.event_definitions.backend.models import PropertyDefinition

    team_id = context.team_id
    if team_id is None:
        raise ValueError("load_property_metadata requires a context with team_id set")

    if not context.team:
        context.team = Team.objects.get(id=team_id)

    # Load event property definitions with their materialized slots in a single query
    event_property_definitions = (
        PropertyDefinition.objects.alias(
            effective_project_id=Coalesce("project_id", "team_id", output_field=models.BigIntegerField())
        )
        .filter(
            effective_project_id=context.team.project_id,
            name__in=event_property_names,
            type__in=[None, PropertyDefinition.Type.EVENT],
        )
        .prefetch_related(
            models.Prefetch(
                "materialized_column_slots",
                queryset=MaterializedColumnSlot.objects.filter(
                    team_id=team_id, state=MaterializedColumnSlotState.READY
                ),
            )
        )
        if event_property_names
        else []
    )

    type_overrides = context.property_type_overrides or {}

    event_properties: dict[str, dict[str, str | None]] = {}
    for prop_def in event_property_definitions:
        if not prop_def.property_type:
            continue

        prop_type = type_overrides.get(prop_def.name, prop_def.property_type)
        prop_info: dict[str, str | None] = {"type": prop_type}
        prefetched_slots = prop_def.materialized_column_slots.all()
        if prefetched_slots:
            prop_info["dmat"] = f"{DMAT_STRING_COLUMN_NAME_PREFIX}{prefetched_slots[0].slot_index}"

        event_properties[prop_def.name] = prop_info

    person_property_values = (
        PropertyDefinition.objects.alias(
            effective_project_id=Coalesce("project_id", "team_id", output_field=models.BigIntegerField())
        )
        .filter(
            effective_project_id=context.team.project_id,
            name__in=person_property_names,
            type=PropertyDefinition.Type.PERSON,
        )
        .values_list("name", "property_type")
        if person_property_names
        else []
    )
    person_properties: dict[str, dict[str, str | None]] = {
        name: {"type": property_type} for name, property_type in person_property_values if property_type
    }

    group_properties: dict[str, dict[str, str | None]] = {}
    for group_id, properties in group_property_names.items():
        if not properties:
            continue
        group_property_values = (
            PropertyDefinition.objects.alias(
                effective_project_id=Coalesce("project_id", "team_id", output_field=models.BigIntegerField())
            )
            .filter(
                effective_project_id=context.team.project_id,
                name__in=properties,
                type=PropertyDefinition.Type.GROUP,
                group_type_index=group_id,
            )
            .values_list("name", "property_type")
        )
        group_properties.update(
            {
                f"{group_id}_{name}": {"type": property_type}
                for name, property_type in group_property_values
                if property_type
            }
        )

    return PropertyMetadata(
        event_properties=event_properties,
        person_properties=person_properties,
        group_properties=group_properties,
        # functools.cache on a fresh wrapper = one registry fetch per bundle (per query), and only
        # if a materialized-column lookup actually happens (see the field docstring on laziness).
        materialized_columns=cache(get_enabled_materialized_columns_by_table),
    )
