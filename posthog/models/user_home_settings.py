from django.db import models

from posthog.models.utils import RootTeamMixin, UUIDTModel


class UserHomeSettings(UUIDTModel, RootTeamMixin):
    """Stores personalized navigation settings such as pinned tabs and the homepage for a user within a team."""

    user = models.ForeignKey(
        "User",
        on_delete=models.CASCADE,
        related_name="home_settings",
        null=True,
        blank=True,
    )
    team = models.ForeignKey("Team", on_delete=models.CASCADE, null=True, blank=True)
    tabs = models.JSONField(default=list, blank=True)
    homepage = models.JSONField(default=dict, blank=True, null=True)
    # The dashboard on this user's Today page. Without a constraint, adding the column takes no lock on posthog_dashboard.
    # A deleted dashboard leaves its id behind, and readers treat a pick they cannot view as no pick, so the user
    # falls back to the project's dashboard however the dashboard went away.
    primary_dashboard = models.ForeignKey(
        "dashboards.Dashboard",
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    # True once the user picks for themselves, including "no dashboard". Until then the project's dashboard applies.
    primary_dashboard_is_personal = models.BooleanField(default=False, db_default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "user"],
                name="posthog_unique_user_home_settings",
            )
        ]
