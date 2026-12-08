from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import F, Q

from posthog.models.scoping.root_mixin import TeamScopedRootMixin

from products.feature_flags.backend.facade.enums import FeatureFlagReplicatedPart


def all_replicated_parts() -> list[str]:
    return [part.value for part in FeatureFlagReplicatedPart]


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


class FeatureFlagReplica(TeamScopedRootMixin, models.Model):
    """A project that a source flag replicates to, and the state of its replica there.

    ``team`` is the source project. The target project must be linked to it (see FeatureFlagReplicationLink),
    so a replica has one source and can't have replicas.
    """

    class Status(models.TextChoices):
        # Added to the source, not synced yet.
        PENDING = "pending", "Pending"
        SYNCED = "synced", "Synced"
        FAILED = "failed", "Failed"
        # Someone edited the replica, so the source no longer writes it.
        DETACHED = "detached", "Detached"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    # db_constraint=False on both flag relations: adding a constraint locks posthog_featureflag, which every flag write
    # and every flag call count touches.
    # The unique constraint on (source_flag, target_team) indexes it.
    source_flag = models.ForeignKey(
        "FeatureFlag", on_delete=models.CASCADE, related_name="replicas", db_constraint=False, db_index=False
    )
    target_team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    replica_flag = models.ForeignKey(
        "FeatureFlag",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replica_state",
        db_constraint=False,
        # The unique constraint below indexes it.
        db_index=False,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    # The parts of the source that the replica keeps in sync. A part left out arrives once, when the sync creates
    # the replica, and after that each project keeps its own. The key, the name and the variants always sync.
    replicated_parts = ArrayField(models.CharField(max_length=16), default=all_replicated_parts)
    # The source `version` that the replica last received.
    last_synced_version = models.IntegerField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(null=True, blank=True)
    # The sync writes as this person, and checks their access in the target each time: the last person who saved the
    # source or added the project.
    acting_user = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    detached_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False
    )
    detached_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source_flag", "target_team"], name="ff_replica_one_per_target"),
            models.UniqueConstraint(
                fields=["replica_flag"], condition=Q(replica_flag__isnull=False), name="ff_replica_flag_once"
            ),
            models.CheckConstraint(condition=~Q(team=F("target_team")), name="ff_replica_not_same_project"),
        ]
