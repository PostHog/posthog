"""Snapshot materialization: a model that keeps every version of its rows."""

from django.db import models

from rest_framework import serializers

from .incremental_config import CHECK_INCREMENTAL_MAX_QUERY_LENGTH, IncrementalConfigSerializer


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


class CheckMaterializationChangeSerializer(serializers.Serializer):
    """Body of the `check_materialization_change` action: the settings about to be saved. A field left
    out keeps the model's stored value."""

    query = serializers.CharField(
        required=False,
        max_length=CHECK_INCREMENTAL_MAX_QUERY_LENGTH,
        help_text="The HogQL query about to be saved. Omit to keep the stored query.",
    )
    incremental = IncrementalConfigSerializer(
        required=False,
        allow_null=True,
        help_text="The incremental config about to be saved. Null turns incremental off. Omit to keep the stored one.",
    )
    snapshot = SnapshotConfigSerializer(
        required=False,
        allow_null=True,
        help_text="The history config about to be saved. Null stops keeping history. Omit to keep the stored one.",
    )


class MaterializationChangeSerializer(serializers.Serializer):
    """What saving the checked settings does to the model's stored table."""

    rebuilds = serializers.BooleanField(
        help_text="True when the next run rebuilds the whole table from the source, because the query, "
        "incremental column or unique key no longer match what the stored rows were built from."
    )
    history_reset_required = serializers.BooleanField(
        help_text="True when saving deletes the model's recorded history. The save then needs "
        "confirm_history_reset, because the history can't be recreated from the source."
    )
    history_reset_reason = serializers.CharField(
        allow_null=True,
        help_text="One sentence on why the history would be deleted. Null when it is kept.",
    )
