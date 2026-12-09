from django.db import models
from django.db.models.functions import Now

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class SecretOriginBinding(TeamScopedRootMixin, UUIDModel):
    """The origins one secret input value may be sent to, shared by every function and workflow step
    of the team that holds the same value. The plugin server reads and writes these rows on send."""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "fingerprint"], name="unique_secret_origin_binding_fingerprint"),
        ]

    # db_constraint=False: a real FK constraint to posthog_team takes a parent-table lock on creation.
    # db_index=False: the unique (team, fingerprint) index already leads with team_id.
    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    fingerprint = models.CharField(
        max_length=64, help_text="Hex HMAC-SHA256 of '<team_id>:<value>' under CDP_SECRET_FINGERPRINT_KEYS."
    )
    # db_default on every column the plugin server may leave out of its raw INSERT.
    origins = models.JSONField(
        default=list, db_default=[], help_text="Normalized scheme://host[:port] origins the value may be sent to."
    )
    learn_version = models.CharField(
        max_length=200,
        null=True,
        blank=True,
        help_text="The '<kind>:<id>:<version>' config whose sends may add origins. Null when none may.",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_default=Now())
    updated_at = models.DateTimeField(auto_now=True, db_default=Now())

    def __str__(self) -> str:
        return f"SecretOriginBinding {self.team_id}:{self.fingerprint[:12]}"
