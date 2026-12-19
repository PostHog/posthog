from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models.functions import Now

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class MetricSuggestion(TeamScopedRootMixin, UUIDModel):
    """The draft for one measure that the proposed metrics flow found for a team, keyed by the measure fingerprint.

    A later run reuses the stored draft, so only a measure with no draft costs a model call. ``proposal``
    holds a ``ProposedMetric`` on the rows whose measure leads a proposal in the latest run, and is null
    on every other row.

    The text fields hold a marker in place of each credential in a known format. Every other value of the team's
    queries stays as it is.
    """

    # The unique constraint leads with the team, so it serves every read by team without its own index.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    fingerprint_digest = models.CharField(max_length=64, help_text="Digest of the measure fingerprint.")
    noise = models.BooleanField(
        default=False, help_text="The drafter called the measure noise, so the measure gets no proposal."
    )
    name = models.TextField(blank=True, default="", help_text="Drafted metric name.")
    description = models.TextField(blank=True, default="", help_text="Drafted metric description.")
    definition = models.TextField(
        blank=True, default="", help_text="Drafted HogQL definition. Empty when the drafted query did not parse."
    )
    merge_key = models.TextField(
        blank=True, default="", help_text="Drafted phrase for the measure. Two drafts with one phrase may merge."
    )
    draft_model = models.CharField(max_length=64, help_text="Model that wrote the draft.")
    proposal = models.JSONField(
        null=True, blank=True, help_text="The proposal this measure leads in the latest run, or null."
    )
    sample_tables = ArrayField(
        models.TextField(),
        null=True,
        blank=True,
        help_text="The tables that the measure's example queries read, from every run that proposed it. Null when a "
        "query did not parse. A read of the list checks them against the reader's table access.",
    )
    sample_insights = ArrayField(
        models.CharField(max_length=12),
        null=True,
        blank=True,
        help_text="The short ids of the saved insights that ran the example query, when no other surface ran it. A "
        "reader who can open none of them does not see the proposal. Null when another surface ran the query.",
    )
    # Nullable, because the migration risk check reads a column with only a database default as a table rewrite. The
    # database default fills each existing row, and each write of a run sets the time.
    renewed_at = models.DateTimeField(
        null=True,
        db_default=Now(),
        help_text="When a run last listed this measure. A row that no run renews for 30 days is deleted.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "fingerprint_digest"], name="dc_metric_suggestion_measure"),
        ]
        indexes = [
            # The weekly cleanup finds the expired rows of every team, so the team-led index cannot serve it.
            models.Index(fields=["renewed_at"], name="dc_metric_sugg_expiry_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.team_id} {self.fingerprint_digest[:12]} {self.name}"
