from django.conf import settings
from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

REGISTRATION_ID_PREFIX = "reg_"


class AgentRegistration(TeamScopedRootMixin, UUIDModel):
    """An organization and project that an agent created with the auth.md `anonymous` identity type.

    The organization has no members until a person claims it. A row that is still unclaimed at `expires_at`
    is deleted together with its organization and all of its data.
    """

    class Status(models.TextChoices):
        UNCLAIMED = "unclaimed"
        CLAIMED = "claimed"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # A person may move the claimed project into another organization and delete the empty one, and the agent
    # keeps working in the project.
    organization = models.ForeignKey(
        "posthog.Organization", on_delete=models.SET_NULL, null=True, db_constraint=False, related_name="+"
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.UNCLAIMED)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    # A keyed hash, so the cap on live registrations per address works without storing the address.
    created_ip_hash = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    operator_terms_accepted_at = models.DateTimeField(null=True, blank=True)
    claimer_terms_accepted_at = models.DateTimeField(null=True, blank=True)

    # Only hashes are stored. The agent gets each secret once, in the response that creates it.
    claim_token_hash = models.CharField(max_length=128, unique=True)
    claim_attempt_token_hash = models.CharField(max_length=128, null=True, blank=True, unique=True)
    claim_user_code_hash = models.CharField(max_length=128, null=True, blank=True)
    claim_email = models.EmailField(null=True, blank=True)
    claim_attempt_expires_at = models.DateTimeField(null=True, blank=True)
    claim_attempt_failures = models.PositiveSmallIntegerField(default=0)
    claim_last_polled_at = models.DateTimeField(null=True, blank=True)
    claim_poll_interval_seconds = models.PositiveSmallIntegerField(default=5)

    claimed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_constraint=False,
        related_name="+",
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    # Every identity assertion carries the version it was minted at, so bumping it revokes all earlier ones.
    assertion_version = models.PositiveIntegerField(default=1)

    class Meta:
        indexes = [models.Index(fields=["status", "expires_at"], name="agent_registration_expiry_idx")]

    @property
    def registration_id(self) -> str:
        return f"{REGISTRATION_ID_PREFIX}{self.id}"
