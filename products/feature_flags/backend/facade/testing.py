from products.feature_flags.backend.models.feature_flag import FeatureFlag


def create_flag_for_test(*, team_id: int, key: str) -> int:
    """Seed a feature flag row with the model defaults, and return its id."""
    return FeatureFlag.objects.create(team_id=team_id, key=key).id
