from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import CreatedMetaFields, UpdatedMetaFields, UUIDModel, sane_repr

from products.warehouse_sources.backend.types import WarehouseCatalogHintDropReason, WarehouseCatalogHintStatus


class WarehouseCatalogHint(TeamScopedRootMixin, CreatedMetaFields, UpdatedMetaFields, UUIDModel):
    """A description of a source table or column that an agent took from the project's source code.

    An agent sends hints before the table syncs, so a hint names the table and the column the way the
    source lists them. A later hint for the same column replaces the earlier one. An empty `column_name`
    describes the whole table.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    # The unique constraint below leads with `source`, so it serves the lookups an index on the key would.
    source = models.ForeignKey(
        "warehouse_sources.ExternalDataSource", on_delete=models.CASCADE, db_index=False, related_name="+"
    )
    table_name = models.CharField(max_length=400)
    column_name = models.CharField(max_length=400, blank=True, default="")
    description = models.TextField()
    code_path = models.CharField(max_length=512)
    code_line = models.PositiveIntegerField(null=True, blank=True)
    commit_sha = models.CharField(max_length=40, blank=True, default="")
    # Database defaults too, so an API pod still on the previous release can insert a hint after the migration.
    status = models.CharField(
        max_length=16,
        choices=WarehouseCatalogHintStatus.choices,
        default=WarehouseCatalogHintStatus.PENDING,
        db_default=WarehouseCatalogHintStatus.PENDING,
    )
    drop_reason = models.CharField(
        max_length=32, choices=WarehouseCatalogHintDropReason.choices, blank=True, default="", db_default=""
    )

    __repr__ = sane_repr("source_id", "table_name", "column_name")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "table_name", "column_name"], name="unique_catalog_hint_per_column"
            ),
        ]
