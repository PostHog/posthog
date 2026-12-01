from collections.abc import Callable

from posthog.models import Team, User

from .api import has_new_issue_alert, has_running_experiment, uses_error_tracking, uses_feature_flags

HIGHLIGHT_SOURCES = ()

SEASONAL_FACTS: dict[str, Callable[[Team, User], bool]] = {
    "uses_error_tracking": uses_error_tracking,
    "has_new_issue_alert": has_new_issue_alert,
    "has_running_experiment": has_running_experiment,
    "has_active_flags": uses_feature_flags,
}
