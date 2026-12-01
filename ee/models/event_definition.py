from django.contrib.postgres.fields import ArrayField
from django.db import models

from products.event_definitions.backend.facade.api import copy_definition_metadata_on_commit
from products.event_definitions.backend.facade.contracts import DefinitionMetadata
from products.event_definitions.backend.models import EventDefinition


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

    # Set on an instance that `from_metadata` built, which must not be saved
    _from_metadata = False

    @classmethod
    def from_metadata(
        cls, definition: EventDefinition, metadata: DefinitionMetadata | None
    ) -> "EnterpriseEventDefinition":
        """The definition with its metadata, to read and serialize.

        The metadata table is the source of truth, and edits write it through `update_definition_metadata`,
        so this instance can't be saved. A definition nobody edited gets the defaults.
        """
        instance = cls(eventdefinition_ptr_id=definition.id)
        instance.__dict__.update({key: value for key, value in definition.__dict__.items() if not key.startswith("_")})
        instance._state.adding = False
        instance._state.db = definition._state.db
        values = metadata or DefinitionMetadata(definition_id=definition.id, description="")
        instance.description = values.description
        # None for a definition nobody edited, though a saved ee row always had one
        instance.updated_at = values.updated_at  # type: ignore[assignment]
        instance.updated_by_id = values.updated_by_id
        instance.verified = values.verified
        instance.verified_at = values.verified_at
        instance.verified_by_id = values.verified_by_id
        instance.hidden = values.hidden
        instance.owner_id = values.owner_id
        instance.default_columns = list(values.default_columns) if values.default_columns is not None else None
        instance._from_metadata = True
        return instance

    def save(self, *args, **kwargs) -> None:
        if self._from_metadata:
            raise RuntimeError("Edits to a definition's metadata go through update_definition_metadata")
        super().save(*args, **kwargs)
        # Keep the team-scoped metadata table in step while ee rows are still saved
        copy_definition_metadata_on_commit("event", self.pk)
