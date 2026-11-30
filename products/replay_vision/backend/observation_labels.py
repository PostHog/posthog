"""Rating an observation, shared by the API and the assistant tool so both write and count it the same way."""

from typing import Any
from uuid import UUID

from django.db import transaction

from posthog.dataclasses import frozen
from posthog.models.user import User

from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.models.replay_observation_label import ReplayObservationLabel

RATED_EVENT = "replay_vision_observation_rated"


@frozen
class ObservationRating:
    label: ReplayObservationLabel
    scanner_id: UUID
    is_new: bool
    verdict_changed: bool
    feedback_changed: bool

    @property
    def changed(self) -> bool:
        """False for a save that rewrote the same values, which the feedback box's autosave sends often.

        Reporting those would count one rated session many times over.
        """
        return self.verdict_changed or self.feedback_changed

    @property
    def event_properties(self) -> dict[str, Any]:
        return {
            "observation_id": str(self.label.observation_id),
            "scanner_id": str(self.scanner_id),
            "is_correct": self.label.is_correct,
            "has_feedback": bool(self.label.feedback),
            # Count `is_new` for rated sessions; count the event itself for rating activity.
            "is_new": self.is_new,
            "verdict_changed": self.verdict_changed,
        }


def rate_observation(
    *, observation: ReplayObservation, user: User, is_correct: bool, feedback: str
) -> ObservationRating:
    """Set the one shared rating an observation has, replacing any earlier one."""
    with transaction.atomic():
        # Locks the parent row so two concurrent first-time ratings serialize: unlocked, both see no label,
        # both insert, and the loser hits the one-to-one constraint. `only("pk")` because the lock is the
        # point, and the full row drags its JSONB columns along.
        ReplayObservation.objects.select_for_update().only("pk").filter(
            pk=observation.pk, team_id=observation.team_id
        ).first()
        # Read under the same lock as the write, so the before and after comparison cannot miss a
        # concurrent edit and report a change as a no-op.
        previous = (
            ReplayObservationLabel.objects.filter(observation=observation, team_id=observation.team_id)
            .values("is_correct", "feedback")
            .first()
        )
        label, is_new = ReplayObservationLabel.objects.update_or_create(
            observation=observation,
            team_id=observation.team_id,
            defaults={"is_correct": is_correct, "feedback": feedback, "created_by": user},
        )
    return ObservationRating(
        label=label,
        scanner_id=observation.scanner_id,
        is_new=is_new,
        verdict_changed=previous is None or previous["is_correct"] != label.is_correct,
        feedback_changed=previous is None or previous["feedback"] != label.feedback,
    )
