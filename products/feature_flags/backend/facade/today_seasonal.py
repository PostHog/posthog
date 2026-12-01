from posthog.models import Team, User

from .usage import partial_rollouts


def has_partial_rollout(team: Team, user: User) -> bool:
    return partial_rollouts(team).flags > 0


def partial_rollouts_scheduled(team: Team, user: User) -> bool:
    rollouts = partial_rollouts(team)
    return rollouts.complete and rollouts.unscheduled == 0


SEASONAL_FACTS = {
    "feature_flags.has_partial_rollout": has_partial_rollout,
    "feature_flags.partial_rollouts_scheduled": partial_rollouts_scheduled,
}
