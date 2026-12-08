"""Fixtures other products' tests use to set up feature flags, without importing the flag model."""

from typing import Any

from ..models.feature_flag import FeatureFlag


def create_feature_flag(*, team_id: int, key: str, filters: dict[str, Any], created_by_id: int | None = None) -> int:
    """Stores a flag directly, skipping the serializer's validation and side effects."""
    return FeatureFlag.objects.create(team_id=team_id, key=key, filters=filters, created_by_id=created_by_id).id
