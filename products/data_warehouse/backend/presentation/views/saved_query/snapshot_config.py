"""Snapshot materialization: a model that keeps every version of its rows."""

from django.db import models

from rest_framework import serializers


class SnapshotStrategy(models.TextChoices):
    CHECK = "check", "Check"
    TIMESTAMP = "timestamp", "Timestamp"


class SnapshotConfigSerializer(serializers.Serializer):
    """How a model records a history of its rows, like a dbt snapshot."""

    strategy = serializers.ChoiceField(
        choices=SnapshotStrategy.choices,
        help_text="How a run finds changed rows. 'check' compares every column with the last run, and "
        "dates a change by the run that saw it. 'timestamp' is not available yet.",
    )
    unique_key = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text="Output columns that identify a row. Each key appears once per run and is never null. "
        "A key missing from a run's result is marked as ended at that run.",
    )

    def validate_strategy(self, strategy: str) -> str:
        if strategy != SnapshotStrategy.CHECK:
            raise serializers.ValidationError(
                "Only the 'check' strategy is available. It compares every column with the last run."
            )
        return strategy

    def validate_unique_key(self, unique_key: list[str]) -> list[str]:
        if len(set(unique_key)) != len(unique_key):
            raise serializers.ValidationError("The unique key lists a column more than once.")
        return unique_key
