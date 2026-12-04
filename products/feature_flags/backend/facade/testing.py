"""Test-support facade for feature flags.

Test suites outside this product plant flag rows through here instead of importing the models, so a model that moves
inside the product breaks no suite outside it. Ids go in and ids come out.
"""

import uuid

from django.utils import timezone

from products.feature_flags.backend.models.observation_window import FlagObservationWindow


def create_flag_observation_window_for_test(*, team_id: int, feature_flag_id: int, flag_key: str) -> uuid.UUID:
    config = {"active": True, "filters": {}, "key": flag_key}
    window = FlagObservationWindow.objects.for_team(team_id).create(
        team_id=team_id,
        feature_flag_id=feature_flag_id,
        activity_log_id=uuid.uuid4(),
        edited_at=timezone.now(),
        config_before=config,
        config_after=config,
    )
    return window.id
