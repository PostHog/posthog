from django.db import models
from django.db.models import F, Q

from posthog.models.scoping.root_mixin import TeamScopedRootMixin


class FeatureFlagReplicationLink(TeamScopedRootMixin, models.Model):
    """A project that sends feature flags to another project of the same organization.

    The link replicates nothing by itself: each flag in the sending project opts in.
    A project sends or receives, never both, so changes always go one way and links never chain.
    The service in ``replication.links`` enforces the rules a constraint can't express.
    """

    # related_name="+": the relations cross a product boundary, so they must not add reverse accessors to Team or
    # User. db_constraint=False keeps the migration off the locks on posthog_team and posthog_user.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    target_team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # A project receives from at most one project.
            models.UniqueConstraint(fields=["target_team"], name="ff_replication_link_one_source"),
            models.CheckConstraint(condition=~Q(team=F("target_team")), name="ff_replication_link_not_self"),
        ]
