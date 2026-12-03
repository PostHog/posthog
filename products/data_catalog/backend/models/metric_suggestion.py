from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class MetricSuggestion(TeamScopedRootMixin, UUIDModel):
    """The draft for one measure that the proposed metrics flow found for a team, keyed by the measure fingerprint.

    A later run reuses the stored draft, so only a measure with no draft costs a model call. ``proposal``
    holds a ``ProposedMetric`` on the rows whose measure leads a proposal in the latest run, and is null
    on every other row.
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
    sample_sql = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="An example query of the measure from the latest run that proposed it, cut to the stored length. "
        "A read of the list checks it against the reader's table access.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "fingerprint_digest"], name="dc_metric_suggestion_measure"),
        ]

    def __str__(self) -> str:
        return f"{self.team_id} {self.fingerprint_digest[:12]} {self.name}"
