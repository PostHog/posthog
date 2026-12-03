from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import CreatedMetaFields, UpdatedMetaFields, UUIDModel, sane_repr

from ..facade.enums import JoinCandidateOrigin, JoinCandidateStatus, JoinCandidateTargetKind


class JoinCandidate(TeamScopedRootMixin, CreatedMetaFields, UpdatedMetaFields, UUIDModel):
    """A join that a project's source code states, named the way a warehouse source lists its tables.

    An agent sends candidates right after it connects a source, before the first sync, so the tables may not
    exist yet. A later step probes each pending candidate after its tables sync and turns a passing one into a
    ``RelationshipProposal``. A candidate is stored once per source: ``fingerprint`` covers every field that
    names the join, so a later send of the same join updates the stored row.
    """

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )

    source_id = models.UUIDField(help_text="The warehouse source that holds the table the join starts from.")
    table_name = models.CharField(
        max_length=400, help_text="The table the join starts from, with the name the source stores it under."
    )
    column_name = models.CharField(max_length=400, help_text="The column of that table that holds the join key.")

    target_kind = models.CharField(
        max_length=16,
        choices=JoinCandidateTargetKind.choices,
        help_text="table joins to a table of a warehouse source. persons joins to PostHog persons on distinct_id.",
    )
    target_source_id = models.UUIDField(
        null=True, blank=True, help_text="The warehouse source of the target table. Null for a join to persons."
    )
    target_table_name = models.CharField(
        max_length=400,
        blank=True,
        help_text="The target table, with the name its source stores it under. Empty for a join to persons.",
    )
    target_column_name = models.CharField(
        max_length=400,
        blank=True,
        help_text="The target column that holds the join key. Empty for a join to persons, which use distinct_id.",
    )
    origin = models.CharField(
        max_length=16,
        choices=JoinCandidateOrigin.choices,
        help_text="Where the code states the join: an ORM relation, a vendor id column, or a PostHog identify call.",
    )

    # Database defaults too, so an API pod still on the previous release can insert a candidate after the migration.
    status = models.CharField(
        max_length=16,
        choices=JoinCandidateStatus.choices,
        default=JoinCandidateStatus.PENDING.value,
        db_default=JoinCandidateStatus.PENDING.value,
        help_text="pending waits for the probe, proposed has a relationship proposal, dropped failed the probe.",
    )
    drop_reason = models.CharField(
        max_length=32, blank=True, default="", db_default="", help_text="Why the probe dropped the candidate."
    )
    probe_count = models.PositiveSmallIntegerField(
        default=0, db_default=0, help_text="How many times the probe checked the candidate against the synced data."
    )
    last_probed_at = models.DateTimeField(
        null=True, blank=True, help_text="When the probe last checked the candidate. Null until the first check."
    )
    proposal = models.ForeignKey(
        "data_catalog.RelationshipProposal",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
        help_text="The relationship proposal that the probe made from this candidate.",
    )

    fingerprint = models.CharField(
        max_length=64,
        help_text="sha256 of the table, column, target kind, target source, target table and target column.",
    )

    __repr__ = sane_repr("source_id", "table_name", "column_name", "target_kind", "target_table_name")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "source_id", "fingerprint"], name="unique_join_candidate_per_source"
            ),
        ]
