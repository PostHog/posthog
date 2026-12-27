from enum import StrEnum

from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import CreatedMetaFields, UpdatedMetaFields, UUIDModel


class DisplayType(StrEnum):
    TEXT = "text"
    LINK = "link"
    NUMBER = "number"
    CURRENCY = "currency"
    PERCENT = "percent"
    DATE = "date"
    DATETIME = "datetime"
    BOOLEAN = "boolean"
    SELECT = "select"


class TargetType(StrEnum):
    ACCOUNT = "account"
    PERSON = "person"
    GROUP = "group"


class DataType(StrEnum):
    STRING = "string"
    NUMERIC = "numeric"
    BOOLEAN = "boolean"
    DATETIME = "datetime"


DATA_TYPE_BY_DISPLAY_TYPE: dict[DisplayType, DataType] = {
    DisplayType.TEXT: DataType.STRING,
    DisplayType.LINK: DataType.STRING,
    DisplayType.NUMBER: DataType.NUMERIC,
    DisplayType.CURRENCY: DataType.NUMERIC,
    DisplayType.PERCENT: DataType.NUMERIC,
    DisplayType.DATE: DataType.DATETIME,
    DisplayType.DATETIME: DataType.DATETIME,
    DisplayType.BOOLEAN: DataType.BOOLEAN,
    DisplayType.SELECT: DataType.STRING,
}

NUMERIC_DISPLAY_TYPES = [
    display_type.value for display_type, data_type in DATA_TYPE_BY_DISPLAY_TYPE.items() if data_type == DataType.NUMERIC
]


CANONICAL_LAST_SLACK_MESSAGE_AT = "Last Slack message at"

CANONICAL_DISPLAY_TYPE_BY_NAME: dict[str, DisplayType] = {
    CANONICAL_LAST_SLACK_MESSAGE_AT: DisplayType.DATETIME,
}


class CustomPropertyDefinition(TeamScopedRootMixin, UUIDModel, CreatedMetaFields, UpdatedMetaFields):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")

    target_type = models.CharField(
        choices=[(t.value, t.value) for t in TargetType],
        default=TargetType.ACCOUNT.value,
        max_length=20,
        help_text="What entity this property is attached to: an account (default), a person, or a group.",
    )
    # Only set for group targets: which group type (0-4) the property attaches to. Groups are keyed by
    # (group_type_index, group_key), so this pins the type; the source's key_column supplies the key.
    group_type_index = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="For group targets only: the group type index (0-4). Null for account/person targets.",
    )
    name = models.CharField(max_length=400)
    key = models.CharField(
        max_length=400,
        null=True,
        help_text="Snake-cased name, set once on create. SQL queries reference the property by it, so renames keep it.",
    )
    description = models.TextField(null=True)
    display_type = models.CharField(
        choices=[(t.value, t.value) for t in DisplayType], default=DisplayType.TEXT.value, max_length=20
    )
    is_big_number = models.BooleanField(
        default=False, help_text="Whether the property is a big number and should be abbreviated. E.g.: 10,000 -> 10K"
    )
    options = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="For select properties: the allowed options, each {'id', 'label', 'color'}. Null for other types.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "name"],
                name="unique_custom_property_per_team",
            ),
            models.UniqueConstraint(
                fields=["team", "key"],
                condition=models.Q(key__isnull=False),
                name="unique_custom_property_key_per_team",
            ),
            models.CheckConstraint(
                condition=models.Q(is_big_number=False) | models.Q(display_type__in=NUMERIC_DISPLAY_TYPES),
                name="is_big_number_requires_numeric_display_type",
            ),
            models.CheckConstraint(
                condition=~models.Q(target_type=TargetType.GROUP.value) | models.Q(group_type_index__isnull=False),
                name="group_target_requires_group_type_index",
            ),
        ]

    @property
    def data_type(self) -> DataType:
        return DATA_TYPE_BY_DISPLAY_TYPE[DisplayType(self.display_type)]
