from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class SignalHeldRecord(TeamScopedRootMixin, UUIDModel):
    """A warehouse source record held back because it has fewer occurrences than the source's minimum.

    The record's sync watermark has moved past it, so emission reads the held records again by id on later
    syncs, and releases each one when it reaches the minimum (see `emission/occurrence_gate.py`).
    """

    # See `SignalScoutConfig.all_teams` for the rationale on the unscoped sibling manager.
    all_teams = models.Manager()  # noqa: DJ012

    # No single-column index: the unique constraint below leads with team_id.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    source_product = models.CharField(max_length=100)
    source_type = models.CharField(max_length=100)
    source_id = models.CharField(max_length=200)
    held_at = models.DateTimeField()

    class Meta:
        app_label = "signals"
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "source_product", "source_type", "source_id"], name="signals_held_record_unique"
            ),
        ]
