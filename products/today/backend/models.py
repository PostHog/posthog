"""Django models for today. Keep models thin; logic lives in logic/."""

from django.db import models
from django.utils import timezone

from posthog.models.scoping.product_mixin import ProductTeamModel
from posthog.models.utils import uuid7

from .facade.enums import HighlightsStatus, WrappedStatus


class TodayHighlights(ProductTeamModel):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    user_id = models.BigIntegerField()
    local_day = models.DateField()
    key = models.CharField(max_length=32)
    pins_key = models.CharField(max_length=32, default="", db_default="", blank=True)
    status = models.CharField(max_length=16, choices=HighlightsStatus.choices, default=HighlightsStatus.COMPUTING.value)
    content = models.JSONField(default=dict)
    failed_sources = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    ready_at = models.DateTimeField(null=True, blank=True)

    class Meta(ProductTeamModel.Meta):
        indexes = [
            models.Index(fields=["team_id", "user_id", "key", "-created_at"], name="today_highlights_key_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} {self.local_day} {self.status}"


class TodayPulsePins(ProductTeamModel):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    user_id = models.BigIntegerField()
    pins = models.JSONField(default=list)
    hidden = models.JSONField(default=list, db_default=[])
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(ProductTeamModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["team_id", "user_id"], name="today_pulse_pins_unique_user"),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} {len(self.pins)} pins"


class TodaySeasonalProgress(ProductTeamModel):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    user_id = models.BigIntegerField()
    campaign = models.CharField(max_length=100)
    completed_keys = models.JSONField(default=list)
    dismissed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(ProductTeamModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["team_id", "user_id", "campaign"], name="today_seasonal_progress_unique_user"
            ),
        ]
        indexes = [models.Index(fields=["user_id"], name="today_seasonal_progress_user")]

    def __str__(self) -> str:
        return f"{self.user_id} {self.campaign}"


class TodayPlaces(ProductTeamModel):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    user_id = models.BigIntegerField()
    places = models.JSONField(null=True, blank=True)
    rail_display = models.CharField(max_length=16, default="icons-labels", db_default="icons-labels")
    version = models.PositiveIntegerField(default=0, db_default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(ProductTeamModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["team_id", "user_id"], name="today_places_unique_user"),
        ]
        indexes = [models.Index(fields=["user_id"], name="today_places_user")]

    def __str__(self) -> str:
        return f"{self.user_id} places v{self.version}"


class TodayWrapped(ProductTeamModel):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    year = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=16, choices=WrappedStatus.choices, default=WrappedStatus.COMPUTING.value)
    script = models.JSONField(default=dict)
    stats = models.JSONField(default=dict)
    requested_by_user_id = models.BigIntegerField(null=True, blank=True)
    # When the current attempt started. A restart reuses the row and sets this again.
    created_at = models.DateTimeField(default=timezone.now)
    ready_at = models.DateTimeField(null=True, blank=True)

    class Meta(ProductTeamModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["team_id", "year"], name="today_wrapped_unique_year"),
        ]

    def __str__(self) -> str:
        return f"{self.year} {self.status}"
