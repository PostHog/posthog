from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.db import models

from products.event_definitions.backend.facade.api import copy_definition_metadata_on_commit
from products.event_definitions.backend.facade.contracts import DefinitionMetadata
from products.event_definitions.backend.models import EventDefinition

from ee.models.definition_metadata import fill_from_metadata, refuse_save_from_metadata

_METADATA_FIELDS = (
    "description",
    "updated_at",
    "updated_by_id",
    "verified",
    "verified_at",
    "verified_by_id",
    "hidden",
    "owner_id",
    "default_columns",
)


class EnterpriseEventDefinition(EventDefinition):
    owner = models.ForeignKey(
        "posthog.User",
        null=True,
        on_delete=models.SET_NULL,
        related_name="event_definitions",
    )
    description = models.TextField(blank=True, null=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey("posthog.User", null=True, on_delete=models.SET_NULL, blank=True)
    verified = models.BooleanField(default=False, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        "posthog.User",
        null=True,
        on_delete=models.SET_NULL,
        blank=True,
        related_name="verifying_user",
    )
    hidden = models.BooleanField(null=True, blank=True, default=False)
    # Store default columns for event definition view, similar to team.live_events_columns
    default_columns = ArrayField(models.TextField(), null=True, blank=True)

    # Deprecated in favour of app-wide tagging model. See EnterpriseTaggedItem
    deprecated_tags: ArrayField = ArrayField(models.CharField(max_length=32), null=True, blank=True, default=list)
    deprecated_tags_v2: ArrayField = ArrayField(
        models.CharField(max_length=32),
        null=True,
        blank=True,
        default=None,
        db_column="tags",
    )

    @classmethod
    def from_metadata(
        cls, definition: EventDefinition, metadata: DefinitionMetadata | None
    ) -> "EnterpriseEventDefinition":
        """The definition with its metadata, read-only: see `ee.models.definition_metadata`."""
        instance = cls(eventdefinition_ptr_id=definition.id)
        fill_from_metadata(instance, definition, metadata, _METADATA_FIELDS)
        return instance

    def save(self, *args: Any, **kwargs: Any) -> None:
        refuse_save_from_metadata(self)
        super().save(*args, **kwargs)
        copy_definition_metadata_on_commit("event", self.pk)
