from collections.abc import Callable

from posthog.models import Team, User

from .api import list_own_running_experiments


def has_own_running_experiment(team: Team, user: User) -> bool:
    return bool(list_own_running_experiments(team_id=team.id, user_id=user.id, limit=1))


SEASONAL_FACTS: dict[str, Callable[[Team, User], bool]] = {
    "experiments.has_own_running_experiment": has_own_running_experiment
}
